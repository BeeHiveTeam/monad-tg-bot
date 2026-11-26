"""Offline checks for the validator lookup, notifications and stall watchdog."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("monitor_bot", ROOT / "bot.py")
bot = importlib.util.module_from_spec(spec)
with patch.dict(os.environ, {"MONAD_TG_BOT_CONFIG": "/dev/null", "PREFER_IPV4": "0"}), \
        patch("subprocess.run"):
    spec.loader.exec_module(bot)


class Monitoring(unittest.TestCase):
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

    def test_transport_error_logs_only_type(self):
        import io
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

    def test_timeout_stops_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "done"
            self.assertEqual(bot.sh_try(f"(sleep 0.3 && touch '{marker}') | cat", timeout=0.05), (False, ""))
            time.sleep(0.4)
            self.assertFalse(marker.exists())


class StallWatchdog(unittest.TestCase):
    def check_stall(self, metric, expect_calls, code=0, start="2020-01-01", restart_rc="0", allow="0",
                    interrupt_rpc=False, role="full-node"):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            def stub(name, body):
                f = d / name
                f.write_text("#!/bin/sh\n" + body + "\n")
                f.chmod(0o700)
            stub("systemctl", 'case "$1" in is-active) echo active;; show) echo "$START";; '
                 'restart) echo "$2" >> "$CALLS"; exit "$RESTART_RC";; *) exit 99;; esac')
            stub("monad-node-role", 'echo "$ROLE_RESPONSE"')
            stub("curl", 'case "$*" in *eth_blockNumber*) [ "$RPC_UP" = 1 ] && echo \'{"result":"0xa"}\';; '
                 '*) [ -z "$METRIC" ] || echo "monad_state_node_state_self_stake_bps $METRIC";; esac')
            state = d / "state"
            state.write_text("10 1 0\n")
            calls = d / "calls"
            env = dict(os.environ, PATH=f"{d}:{os.environ['PATH']}", STATE=str(state),
                       VSTATE=str(d / "old-role"), METRIC=metric, START=start, CALLS=str(calls),
                       RESTART_RC=restart_rc, ALLOW_VALIDATOR_RESTART=allow, RPC_UP="1",
                       ROLE_CHECK=str(d / "monad-node-role"), ROLE_RESPONSE=role)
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
        self.check_stall("", ["monad-bft"], allow="1")

    def test_unknown_start_time(self):
        self.check_stall("0", [], start="")

    def test_failed_restart(self):
        self.check_stall("0", ["monad-bft"], code=1, restart_rc="1")

    def test_rpc_outage_resets_stall_window(self):
        self.check_stall("0", [], interrupt_rpc=True)
