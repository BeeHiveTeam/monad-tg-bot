"""Run the documented installer against a temporary destination and fake downloads."""
from pathlib import Path
import subprocess
import tempfile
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
        for name in ("validator_feed.py", "bot.py", "monad-node-role", "monad-stall-watchdog", "mf-announce-watch"):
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
