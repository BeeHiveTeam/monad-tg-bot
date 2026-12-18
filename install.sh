#!/usr/bin/env bash
#
# monad-tg-bot installer.
#
#   curl -fsSL https://raw.githubusercontent.com/BeeHiveTeam/monad-tg-bot/main/install.sh | bash
#
# Run this ON the Monad node: the bot reads systemd unit state, disk usage and the local RPC,
# none of which are visible from elsewhere. Tokens are read without echo and never reach the
# shell history. Re-running keeps an existing config and never touches state.
#
# Unattended:
#   BOT_TOKEN=... ALLOWED_CHAT_IDS=123456 bash install.sh

set -euo pipefail

REPO_RAW="https://raw.githubusercontent.com/BeeHiveTeam/monad-tg-bot/main"
DEST="${MONAD_BOT_DIR:-/opt/monad-tg-bot}"
SERVICE="monad-tg-bot"

if [ -t 1 ]; then B=$'\033[1m'; G=$'\033[32m'; Y=$'\033[33m'; R=$'\033[31m'; N=$'\033[0m'
else B=""; G=""; Y=""; R=""; N=""; fi
say()  { printf '%s\n' "$*"; }
ok()   { printf '%s✓%s %s\n' "$G" "$N" "$*"; }
warn() { printf '%s!%s %s\n' "$Y" "$N" "$*"; }
die()  { printf '%s✗%s %s\n' "$R" "$N" "$*" >&2; exit 1; }

# Piped into bash, stdin is the script — prompts must come from the terminal. Probe by opening
# /dev/tty: it can exist and still be unopenable (container, cron), where a -r test passes and
# every read then returns empty, which would write a config with no token in it.
if { : < /dev/tty; } 2>/dev/null; then HAVE_TTY=1; else HAVE_TTY=0; fi
ask() { local p="$1" d="${2:-}" a=""
        if [ "$HAVE_TTY" -eq 1 ]; then printf '%s' "$p" > /dev/tty; read -r a < /dev/tty || a=""; fi
        printf '%s' "${a:-$d}"; }
ask_secret() { local p="$1" a=""
        if [ "$HAVE_TTY" -eq 1 ]; then printf '%s' "$p" > /dev/tty; read -rs a < /dev/tty || a=""
        printf '\n' > /dev/tty; fi
        printf '%s' "$a"; }

ENV_TOKEN="${BOT_TOKEN:-}"; ENV_CHATS="${ALLOWED_CHAT_IDS:-}"

say ""
say "${B}monad-tg-bot — Monad node watcher${N}"
say "Alerts on service, sync, disk and waltrace state; answers /status /sync /disk /node."
say ""

# ── preflight ────────────────────────────────────────────────────────────────
command -v python3 >/dev/null 2>&1 || die "python3 not found. Install Python 3.8+ and re-run."
python3 - <<'EOF' || die "Python is too old — 3.8+ required."
import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)
EOF
ok "Python $(python3 -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
command -v curl >/dev/null 2>&1 || die "curl not found."

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  command -v sudo >/dev/null 2>&1 || die "Not root and sudo not found. Re-run as root or set MONAD_BOT_DIR to a writable path."
  SUDO="sudo"
fi

# This bot is only useful on the node itself — say so rather than installing a blind watcher.
if ! systemctl list-unit-files --no-legend 'monad-bft.service' 2>/dev/null | grep '^monad-bft\.service[[:space:]]' > /dev/null; then
  warn "No monad-bft service found on this machine."
  warn "This bot reads unit state and the local RPC — it is meant to run ON the node."
  a=$(ask "Continue anyway? [y/N]: " "n")
  case "$a" in y|Y|yes) ;; *) die "Aborted. Run this on the Monad node." ;; esac
else
  ok "Found monad-bft on this machine"
fi

HAVE_SYSTEMD=0
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then HAVE_SYSTEMD=1; fi

# Installation creates files and assigns the working directory to the service user.
# Validate the resolved destination before writing anything.
case "$DEST" in
  /*) ;;
  *) die "MONAD_BOT_DIR must be an absolute path (got: $DEST)" ;;
esac
DEST=$(realpath -m -- "$DEST") || die "Could not resolve the install directory."
case "$DEST" in
  *[!A-Za-z0-9/._-]*) die "MONAD_BOT_DIR must not contain spaces or shell metacharacters (got: $DEST)" ;;
esac
case "$DEST" in
  / | /opt | /home | /root | /tmp | /etc | /etc/* | /usr | /usr/* | /var | /var/* | /bin | /bin/* | /sbin | /sbin/* | /lib | /lib/* | /boot | /boot/* | /dev | /dev/* | /proc | /proc/* | /sys | /sys/*)
    die "Refusing to install into a system directory: $DEST" ;;
esac

say ""
say "Install directory: ${B}${DEST}${N}"

# A checkout supplies its own matching files. A standalone/piped installer uses GitHub.
checkout=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
  if [[ -e "$here/.git" && -f "$here/config.env.example" ]]; then checkout=$here; fi
fi
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
for f in bot.py tools_feed.py validator_feed.py config.env.example monad-tg-bot.service monad-stall-watchdog monad-node-role mf-announce-watch; do
  if [[ -n "$checkout" ]]; then
    cp -- "$checkout/$f" "$TMP/$f" || die "Missing checkout file: $f"
  else
    curl -fsSL "$REPO_RAW/$f" -o "$TMP/$f" || die "Could not download $f"
  fi
done
python3 -m py_compile "$TMP/bot.py" "$TMP/tools_feed.py" "$TMP/validator_feed.py" || die "Downloaded bot.py does not compile — not installing it."
python3 -m py_compile "$TMP/mf-announce-watch" || die "Downloaded mf-announce-watch does not compile — not installing it."
bash -n "$TMP/monad-node-role" && bash -n "$TMP/monad-stall-watchdog" || die "Invalid role or watchdog script"
ok "Prepared bot and monitoring scripts"

# ── config ───────────────────────────────────────────────────────────────────
CFG="$DEST/config.env"
WRITE_CFG=1
if $SUDO test -f "$CFG"; then
  say ""; warn "$CFG already exists."
  if [ "${MONAD_FORCE:-}" = "1" ]; then
    ok "Overwriting it (MONAD_FORCE=1)."
  else
    a=$(ask "Overwrite it? Existing tokens will be lost. [y/N]: " "n")
    case "$a" in y|Y|yes) ;; *) WRITE_CFG=0; ok "Keeping the existing config. Use MONAD_FORCE=1 to replace it." ;; esac
  fi
fi

if [ "$WRITE_CFG" -eq 1 ]; then
  if [ "$HAVE_TTY" -eq 0 ] && [ -z "$ENV_TOKEN" ]; then
    say ""
    die "No terminal available for the prompts.
   Either download and run it directly:
     curl -fsSLO $REPO_RAW/install.sh && bash install.sh
   or supply the values up front:
     BOT_TOKEN=... ALLOWED_CHAT_IDS=123456 bash install.sh"
  fi

  say ""
  say "${B}Configuration${N} — values are not echoed."
  say ""
  TOKEN="$ENV_TOKEN"
  if [ -z "$TOKEN" ]; then
    say "1. Telegram bot token, from @BotFather."
    TOKEN=$(ask_secret "   token: ")
  else
    ok "1. Token taken from the environment."
  fi
  [ -n "$TOKEN" ] || die "A Telegram token is required."

  say ""
  say "2. Chat ids allowed to talk to the bot, comma-separated."
  say "   Enter only IDs you control. For one chat you can pair it from this terminal."
  CHATS="$ENV_CHATS"
  [ -n "$CHATS" ] || CHATS=$(ask "   chat ids (Enter to pair one chat): ")
  if [ -z "$CHATS" ]; then
    [ "$HAVE_TTY" -eq 1 ] || die "Set ALLOWED_CHAT_IDS for unattended setup."
    PAIR_COMMAND="/pair_$(python3 -c 'import secrets; print(secrets.token_hex(12))')"
    printf '   Send %s to this bot from your intended chat.\n' "$PAIR_COMMAND" > /dev/tty
    ask "   Press Enter after sending it: " >/dev/null
    # Not in argv: /proc/PID/cmdline is world-readable and `ps` would show the token.
    CHATS=$(printf 'url = "https://api.telegram.org/bot%s/getUpdates"\n' "$TOKEN" \
      | curl -fsS --config - 2>/dev/null \
      | python3 -c '
import json,sys
reply = json.load(sys.stdin)
ids = set()
for update in reply.get("result", []) if reply.get("ok") else []:
    message = update.get("message") or update.get("channel_post") or {}
    chat = message.get("chat", {}).get("id")
    if message.get("text") == sys.argv[1] and type(chat) is int and chat:
        ids.add(chat)
if len(ids) == 1:
    print(ids.pop())' "$PAIR_COMMAND") || die "Could not verify pairing with Telegram. Re-run or enter your chat ID."
    [ -n "$CHATS" ] || die "Pairing must match exactly one chat. Re-run or enter your chat ID."
    case "$(ask "   Authorize chat $CHATS? [y/N]: " "n")" in
      y|Y|yes) ;; *) die "Chat was not authorized." ;;
    esac
  fi
  [[ "$CHATS" != *$'\n'* && "$CHATS" != *$'\r'* &&
     "$CHATS" =~ ^[[:blank:]]*-?[1-9][0-9]*[[:blank:]]*(,[[:blank:]]*-?[1-9][0-9]*[[:blank:]]*)*$ ]] \
    || die "Enter numeric Telegram chat IDs separated by commas."

  TMPCFG="$TMP/config.env"; (umask 077; : > "$TMPCFG")
  {
    echo "BOT_TOKEN=$TOKEN"
    echo "ALLOWED_CHAT_IDS=$CHATS"
  } >> "$TMPCFG"
  # Carry over the tunables from the shipped example so the file is self-documenting.
  grep -E '^#|^(CHECK_INTERVAL|DISK_WARN_PCT|SYNC_LAG_WARN_SEC)=' "$TMP/config.env.example" >> "$TMPCFG" 2>/dev/null || true
fi

$SUDO mkdir -p "$DEST"
$SUDO install -m 644 "$TMP/tools_feed.py" "$DEST/tools_feed.py"
$SUDO install -m 644 "$TMP/validator_feed.py" "$DEST/validator_feed.py"
$SUDO install -m 755 "$TMP/bot.py" "$DEST/bot.py"
$SUDO install -m 644 "$TMP/config.env.example" "$DEST/config.env.example"
$SUDO install -m 755 "$TMP/monad-node-role" "$DEST/monad-node-role"
$SUDO install -m 755 "$TMP/monad-stall-watchdog" "$DEST/monad-stall-watchdog"
$SUDO install -m 755 "$TMP/mf-announce-watch" "$DEST/mf-announce-watch"

if [ "$WRITE_CFG" -eq 1 ]; then
  $SUDO install -m 600 "$TMPCFG" "$CFG"
  ok "Wrote $CFG (mode 600)"
fi

# ── run ──────────────────────────────────────────────────────────────────────
say ""
if [ "$HAVE_SYSTEMD" -eq 1 ]; then
  if [ "$HAVE_TTY" -eq 1 ]; then
    a=$(ask "Install as a systemd service and start it now? [Y/n]: " "y")
    case "$a" in n|N|no) HAVE_SYSTEMD=0 ;; esac
  elif [ "${INSTALL_SERVICE:-}" = "1" ]; then
    ok "Installing the systemd service (INSTALL_SERVICE=1)."
  else
    # Writing a root-owned unit is the most intrusive step here; with nobody to ask, do not.
    HAVE_SYSTEMD=0
    warn "No terminal: skipping the systemd service. Re-run with INSTALL_SERVICE=1 to install it."
  fi
fi

if [ "$HAVE_SYSTEMD" -eq 1 ]; then
  RUN_USER="${SUDO_USER:-$(id -un)}"
  $SUDO chown -h "$RUN_USER" "$DEST" "$CFG"
  for runtime_file in state.json validator.json; do
    if $SUDO test -f "$DEST/$runtime_file"; then
      $SUDO chown -h "$RUN_USER" "$DEST/$runtime_file"
    fi
  done
  sed -e "s|^User=.*|User=$RUN_USER|" \
      -e "s|^WorkingDirectory=.*|WorkingDirectory=$DEST|" \
      -e "s|^ExecStart=.*|ExecStart=$(command -v python3) $DEST/bot.py|" \
      -e "s|^Environment=MONAD_BOT_DIR=.*|Environment=MONAD_BOT_DIR=$DEST|" \
      "$TMP/monad-tg-bot.service" > "$TMP/unit"
  UNIT="/etc/systemd/system/${SERVICE}.service"
  if $SUDO test -f "$UNIT" 2>/dev/null; then
    OLD_WD=$($SUDO grep -m1 '^WorkingDirectory=' "$UNIT" 2>/dev/null | cut -d= -f2- || true)
    if [ -n "$OLD_WD" ] && [ "$OLD_WD" != "$DEST" ]; then
      warn "An existing $SERVICE unit points at $OLD_WD, not $DEST."
      a=$(ask "Replace it? The old unit is backed up. [y/N]: " "n")
      case "$a" in y|Y|yes) ;; *) die "Left the existing service alone. Nothing was changed." ;; esac
    fi
    $SUDO cp "$UNIT" "${UNIT}.bak-$(date +%Y%m%d%H%M%S)" 2>/dev/null || true
  fi
  $SUDO cp "$TMP/unit" "$UNIT"
  $SUDO systemctl daemon-reload
  # enable + restart, not `enable --now`: on a re-run the service is already active, and starting
  # an active unit is a no-op — the old bot kept running from memory while this script printed
  # "running" and "Done". restart loads the bot.py and config just written, and starts it if stopped.
  $SUDO systemctl enable "$SERVICE" >/dev/null 2>&1 || die "systemctl enable failed."
  $SUDO systemctl restart "$SERVICE" >/dev/null 2>&1 || die "systemctl restart failed."
  sleep 3
  if $SUDO systemctl is-active --quiet "$SERVICE"; then
    ok "Service ${SERVICE} is running as ${RUN_USER}."
  else
    warn "Service is not active. Recent log:"
    $SUDO journalctl -u "$SERVICE" -n 15 --no-pager || true
    die "Start failed — fix the above and run: sudo systemctl restart $SERVICE"
  fi
  say ""
  say "  logs:    ${B}sudo journalctl -u $SERVICE -f${N}"
  say "  restart: ${B}sudo systemctl restart $SERVICE${N}"
else
  say "Run it with:"
  say "  ${B}${SUDO:+$SUDO env }MONAD_BOT_DIR=$DEST python3 $DEST/bot.py${N}"
fi

say ""
# Root runs these from cron, so root must own the copy it runs: $DEST belongs to $RUN_USER, and a
# script there in root's crontab made whoever controls the bot root within minutes (audit A5).
say "Optional: ${B}monad-stall-watchdog${N} restarts monad-bft if blocks stop advancing;"
say "${B}mf-announce-watch${N} sends each new Monad Foundation announcement, signature checked."
say "Install root-owned copies and run those from root's crontab (never the files in $DEST):"
say "  ${B}sudo install -o root -g root -m 755 $DEST/monad-node-role $DEST/monad-stall-watchdog $DEST/mf-announce-watch /usr/local/bin/${N}"
say "  ${B}*/5 * * * * /usr/local/bin/monad-stall-watchdog >> /var/log/monad-stall-watchdog.log 2>&1${N}"
say "  ${B}*/10 * * * * CFG=$DEST/config.env /usr/local/bin/mf-announce-watch >> /var/log/mf-announce-watch.log 2>&1${N}"
say "  (re-run the install line after each update: cron keeps running the old copy until then)"
say ""
ok "Done. Send the bot ${B}/status${N} to check it answers."
say ""
