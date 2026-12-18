"""Run the documented installer against a temporary destination and fake downloads."""
from pathlib import Path
import json
import os
import pty
import re
import select
import subprocess
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parent


class Installer(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.dest = self.root / "installed"
        self.env = {
            "PATH": str(self.root) + ":/usr/bin:/bin", "MONAD_BOT_DIR": str(self.dest),
            "ALLOWED_CHAT_IDS": "12345", "BOT_TOKEN": "fixture", "CHECKOUT": str(ROOT),
        }
        self.stub("systemctl", 'test "$1" = list-unit-files || exit 9\necho "monad-bft.service enabled"')
        self.stub("id", 'test "$1" = -u && echo 1000')
        self.stub("sudo", 'for dest do :; done\n'
                  'case "$dest" in "$MONAD_BOT_DIR"|"$MONAD_BOT_DIR"/*) ;; *) exit 9;; esac\n'
                  'case "$1" in mkdir|install|cp|chmod|test) exec "$@";; *) exit 9;; esac')
        self.stub("curl", 'test "$1" = -fsSL && test "$3" = -o || exit 9\n'
                  'cp "$CHECKOUT/$(basename "$2")" "$4"')

    def stub(self, name, commands):
        path = self.root / name
        path.write_text("#!/bin/sh\n" + commands + "\n")
        path.chmod(0o700)

    def install(self, piped=False, **env):
        return subprocess.run(["bash"] if piped else ["bash", str(ROOT / "install.sh")],
                              input=(ROOT / "install.sh").read_text() if piped else "",
                              cwd=self.root, env={**self.env, **env}, text=True, capture_output=True,
                              timeout=8, start_new_session=True)

    def test_checkout_stream_and_upgrade_preserve_config_and_state(self):
        self.stub("curl", "exit 7")
        self.assertEqual(self.install().returncode, 0)
        cfg = self.dest / "config.env"
        original = cfg.read_bytes()
        self.assertEqual(cfg.stat().st_mode & 0o777, 0o600)
        (self.dest / "state.json").write_text('{"offset": 21}')
        self.stub("curl", 'cp "$CHECKOUT/$(basename "$2")" "$4"')
        result = self.install(piped=True, BOT_TOKEN="replaced")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in ("validator_feed.py", "tools_feed.py", "bot.py", "monad-node-role", "monad-stall-watchdog", "mf-announce-watch"):
            self.assertEqual((self.dest / name).read_bytes(), (ROOT / name).read_bytes())
        self.assertEqual(cfg.read_bytes(), original)
        self.assertEqual((self.dest / "state.json").read_text(), '{"offset": 21}')
        self.assertIn("MONAD_BOT_DIR=" + str(self.dest), result.stdout)

    def test_missing_token_keeps_previous_files(self):
        self.dest.mkdir()
        code = self.dest / "bot.py"
        code.write_text("# existing")
        self.assertNotEqual(self.install(BOT_TOKEN="").returncode, 0)
        self.assertEqual(list(self.dest.iterdir()), [code])
        self.assertEqual(code.read_text(), "# existing")

    def test_unattended_requires_explicit_numeric_recipients(self):
        for ids in ("", "123,invalid", "123,", "123\n456"):
            with self.subTest(ids=ids):
                self.assertNotEqual(self.install(ALLOWED_CHAT_IDS=ids).returncode, 0)
                self.assertFalse((self.dest / "config.env").exists())
        self.assertEqual(self.install(ALLOWED_CHAT_IDS="123, -456").returncode, 0)
        self.assertIn("ALLOWED_CHAT_IDS=123, -456\n", (self.dest / "config.env").read_text())

    def paired_install(self, matching_ids, confirm):
        updates = self.root / "updates.json"
        self.stub("curl", 'cat >/dev/null\ncat "$UPDATES_FILE"')
        pid, terminal = pty.fork()
        if pid == 0:
            env = {**self.env, "ALLOWED_CHAT_IDS": "", "UPDATES_FILE": str(updates)}
            os.execve("/bin/bash", ["bash", str(ROOT / "install.sh")], env)
        transcript = b""
        def until(marker):
            nonlocal transcript
            deadline = time.monotonic() + 5
            while marker not in transcript:
                timeout = deadline - time.monotonic()
                self.assertGreater(timeout, 0, transcript)
                self.assertTrue(select.select([terminal], [], [], timeout)[0], transcript)
                transcript += os.read(terminal, 4096)
        try:
            until(b"Enter to pair one chat")
            os.write(terminal, b"\n")
            until(b"Press Enter after sending")
            command = re.search(rb"/pair_[0-9a-f]{24}", transcript).group().decode()
            messages = [(999, "/start")] + [(cid, command) for cid in matching_ids]
            updates.write_text(json.dumps({"ok": True, "result": [
                {"message": {"chat": {"id": cid}, "text": msg}} for cid, msg in messages]}))
            os.write(terminal, b"\n")
            if len(set(matching_ids)) == 1:
                until(b"Authorize chat")
                os.write(terminal, b"y\n" if confirm else b"\n")
                if confirm and Path("/run/systemd/system").is_dir():
                    until(b"Install as a systemd service")
                    os.write(terminal, b"n\n")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                child, status = os.waitpid(pid, os.WNOHANG)
                if child:
                    pid = None
                    return os.WEXITSTATUS(status) if os.WIFEXITED(status) else -1
                time.sleep(0.02)
            self.fail("installer did not exit")
        finally:
            os.close(terminal)
            if pid is not None:
                os.kill(pid, 9)
                os.waitpid(pid, 0)

    def test_pairing_requires_one_matching_chat_and_confirmation(self):
        for ids in ([], [123, 456], [123]):
            with self.subTest(ids=ids):
                self.assertNotEqual(self.paired_install(ids, confirm=False), 0)
                self.assertFalse((self.dest / "config.env").exists())
        self.assertEqual(self.paired_install([-456, -456], confirm=True), 0)
        chats = [line for line in (self.dest / "config.env").read_text().splitlines()
                 if line.startswith("ALLOWED_CHAT_IDS=")]
        self.assertEqual(chats, ["ALLOWED_CHAT_IDS=-456"])
