"""Regression checks for the standalone role helper. Fake RPC and public synthetic keys."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = Path(__file__).resolve().parent
WANTED = "02" + "11" * 32
OTHER = "03" + "22" * 32
EMPTY = bytes(33).hex()


def record(key=WANTED, bls=None):
    word = lambda n: n.to_bytes(32, "big")
    bls = bls or bytes([0 if key == EMPTY else 0x87]) * 48
    head = word(0 if key == EMPTY else 10) + bytes(9 * 32)
    return "0x" + (head + word(384) + word(480) + word(33) + bytes.fromhex(key) +
                   bytes(31) + word(48) + bls + bytes(16)).hex()


class Rpc(BaseHTTPRequestHandler):
    def reply(self, value):
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(("monad_state_node_state_self_stake_bps " + self.server.bps + "\n" + self.server.labels).encode())

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if req["method"] == "eth_chainId":
            value = self.server.chain
        elif req["method"] == "eth_blockNumber":
            value = self.server.height
        else:
            vid = int(req["params"][0]["data"][10:], 16)
            self.server.calls.append((vid, req["params"][1]))
            value = self.server.records.get(vid, record(EMPTY))
        payload = value if isinstance(value, (dict, bytes)) else dict(result=value)
        self.reply(payload if isinstance(payload, bytes) else dict(jsonrpc="2.0", id=1, **payload))

    def log_message(self, *_):
        pass


class Role(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.rpc = HTTPServer(("127.0.0.1", 0), Rpc)
        thread = threading.Thread(target=self.rpc.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        self.addCleanup(self.rpc.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.rpc.shutdown)
        self.rpc.bps = "0"
        self.rpc.labels = ""
        self.rpc.records = {}
        self.rpc.chain = "0x279f"
        self.rpc.height = "0x20"
        self.rpc.calls = []
        self.env = {
            "PATH": os.environ["PATH"], "ROLE_CONF": self.temp.name + "/absent.conf", "EXPECTED_SECP": WANTED,
            "ROLE_CACHE_DIR": self.temp.name, "MAX_ID": "2", "EXPECTED_CHAIN_ID": "10143",
            "RPC": f"http://127.0.0.1:{self.rpc.server_port}",
            "NODE_METRICS": f"http://127.0.0.1:{self.rpc.server_port}/metrics",
        }

    def ask(self, *flags, script=None):
        r = subprocess.run([script or HERE / "monad-node-role", *flags], env=self.env, capture_output=True,
                           text=True, timeout=10)
        return r.stdout.strip(), r.returncode

    def test_rpc_errors_never_mean_fullnode(self):
        for bad in ({"error": {"code": -32000}}, {"result": None}, {"result": "0x"},
                    b"invalid", "0x" + "ab" * 576, "0x" + "00" * 576):
            with self.subTest(sample=str(bad)[:30]):
                self.rpc.records = {1: bad}
                self.assertEqual(self.ask("--is-validator"), ("unknown", 0))
                self.assertFalse((Path(self.temp.name) / "not_registered").exists())

    def test_missing_bps_and_invalid_bps(self):
        for bps in ("", "-1", "NaN", "10001", "0.43"):
            self.rpc.bps = bps
            self.assertEqual(self.ask("--is-validator"), ("unknown", 0))
        self.assertEqual(self.rpc.calls, [])

    def test_scan_cap_and_canonical_end(self):
        self.rpc.records = {1: record(OTHER), 2: record(OTHER), 3: record()}
        self.assertEqual(self.ask("--is-validator"), ("unknown", 0))
        self.env["MAX_ID"] = "3"
        self.assertEqual(self.ask("--is-validator"), ("validator-prospective", 0))
        self.assertTrue(all(block == "0x20" for _, block in self.rpc.calls))
        self.rpc.records = {1: record(OTHER)}
        self.assertEqual(self.ask("--is-validator"), ("full-node", 1))

    def test_match_only_field_and_strict_abi(self):
        self.rpc.records = {1: record(OTHER, bytes.fromhex(WANTED) + bytes(15))}
        self.assertEqual(self.ask(), ("full-node", 0))
        good = record()
        for offset in (64*10, 64*11, 64*12, 64*15, 64*14 + 10, 64*17 + 40):
            raw = good[2:]
            raw = raw[:offset] + ("0" if raw[offset] == "f" else "f") + raw[offset+1:]
            self.rpc.records = {1: "0x" + raw}
            self.assertEqual(self.ask(), ("unknown", 0))

    def test_old_negative_cache_and_positive_revalidation(self):
        (Path(self.temp.name) / "not_registered").write_text(WANTED + "\n")
        self.rpc.records = {1: record(OTHER), 2: record()}
        self.assertEqual(self.ask(), ("validator-prospective", 0))
        self.assertEqual((Path(self.temp.name) / "validator_id").read_text(), "2\n")
        self.rpc.calls.clear()
        self.assertEqual(self.ask(), ("validator-prospective", 0))
        self.assertEqual(self.rpc.calls, [(2, "0x20")])
        self.rpc.records[2] = {"error": {}}
        self.assertEqual(self.ask(), ("unknown", 0))

    def test_height_and_deadline(self):
        self.rpc.height = "0xgarbage"
        self.assertEqual(self.ask(), ("unknown", 0))
        self.rpc.height = "0x20"
        self.env["DEADLINE_S"] = "0"
        self.assertEqual(self.ask(), ("unknown", 0))
        self.assertEqual(self.rpc.calls, [])

    def test_network_mismatch_blocks_fullnode(self):
        self.rpc.chain = "0x8f"
        self.assertEqual(self.ask(), ("unknown", 0))
        self.assertEqual(self.rpc.calls, [])
        self.rpc.chain = "0x279f"
        self.env.pop("EXPECTED_CHAIN_ID")
        self.assertEqual(self.ask(), ("unknown", 0))

    def test_network_labels_and_operator_override_agree(self):
        self.env.pop("EXPECTED_CHAIN_ID")
        self.rpc.labels = 'monad_info{network="testnet"} 1\n'
        self.assertEqual(self.ask(), ("full-node", 0))
        self.rpc.calls.clear()
        self.env["EXPECTED_CHAIN_ID"] = "143"
        self.assertEqual(self.ask("--is-validator"), ("unknown", 0))
        self.env.pop("EXPECTED_CHAIN_ID")
        self.rpc.labels += 'monad_info{network="mainnet"} 1\n'
        self.assertEqual(self.ask("--is-validator"), ("unknown", 0))
        self.assertEqual(self.rpc.calls, [])

    def test_role_uses_the_local_public_identity(self):
        path = Path(self.temp.name) / "public"
        self.env.pop("EXPECTED_SECP")
        self.env["ROLE_PUBKEY_FILE"] = str(path)
        self.rpc.records = {1: record()}
        self.assertEqual(self.ask(), ("unknown", 0))
        path.write_text(f"public:Secp public key: {WANTED}\n")
        self.assertEqual(self.ask(), ("validator-prospective", 0))
        path.write_text(path.read_text() * 2)
        self.assertEqual(self.ask(), ("unknown", 0))

    def test_active_and_bad_pubkey(self):
        self.rpc.bps = "4.9e1"
        self.assertEqual(self.ask("--is-active"), ("validator-active", 0))
        self.rpc.bps = "0"
        self.env["EXPECTED_SECP"] = "02"
        self.assertEqual(self.ask(), ("unknown", 0))
        self.assertEqual(self.rpc.calls, [])

    @unittest.skipUnless(os.environ.get("BASELINE_ROLE_SCRIPT"), "set BASELINE_ROLE_SCRIPT to check original")
    def test_original_bug_with_same_rpc(self):
        self.rpc.records = {1: {"error": {"code": -32000}}, 2: {"error": {"code": -32000}}}
        self.assertEqual(self.ask("--is-validator", script=os.environ["BASELINE_ROLE_SCRIPT"]), ("full-node", 1))
        self.assertTrue((Path(self.temp.name) / "not_registered").exists())
        self.assertEqual(self.ask("--is-validator"), ("unknown", 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
