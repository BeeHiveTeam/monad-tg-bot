# monad-tg-bot

A tiny, dependency-free Telegram bot for monitoring a [Monad](https://monad.xyz) node:
push alerts on incidents + on-demand status commands. Pure Python stdlib
(`urllib`/`json`/`subprocess`), runs as a systemd service.

Companion to [monad-tools](https://github.com/BeeHiveTeam/monad-tools) and
[monad-grafana](https://github.com/BeeHiveTeam/monad-grafana).

## Install

One line, on the Monad node itself:

```
curl -fsSL https://raw.githubusercontent.com/BeeHiveTeam/monad-tg-bot/main/install.sh | bash
```

It checks Python, downloads and compile-checks `bot.py`, asks for the token (never echoed,
never in shell history), writes `config.env` with mode `600`, and offers to install and start
the systemd unit — rewriting `User=` and the paths for this machine. Re-running keeps an
existing config; pass `MONAD_FORCE=1` to replace it.

For the allowlist, enter the numeric IDs of the chats you control. Interactive setup can
pair one chat by asking you to send a one-time command there and confirm its ID in the
terminal. Unattended setup requires an explicit `ALLOWED_CHAT_IDS`.

Unattended, or on a box with no terminal:

```
BOT_TOKEN=... ALLOWED_CHAT_IDS=123456 [INSTALL_SERVICE=1] bash install.sh
```

Install elsewhere with `MONAD_BOT_DIR=/path`. The generated service reads its config and stores state and the validator cache there. Set the same variable when starting the bot manually.

The bot reads active stake from native BFT metrics on `:9143` and identifies the validator
by comparing the public key in `NODE_PUBKEY_FILE` with the staking registry. Point this
setting to a readable public identity file containing one `Secp public key:` entry. The
standalone role helper accepts `ROLE_PUBKEY_FILE` or `EXPECTED_SECP` in its configuration.
Prometheus monitors native BFT and RPC endpoints separately. The bot uses each alert's
`service` label to distinguish their failures and recoveries.

## Features

**Push alerts** (sent only on state change, no spam):
- 🔴 a node service (`monad-bft` / `monad-execution` / `monad-rpc`) goes down — and ✅ recovery
- 🔄 a service restarts (tagged as expected when it matches a waltrace-watchdog action)
- ⚠️ waltrace auto-restart detected (counter from the watchdog log)
- 🟡 sync falls behind (block lag over threshold) / 🔴 RPC unreachable — and ✅ recovery
- 🟡 disk `/` usage crosses the warning threshold

**Commands** (answered only for authorized chat IDs):

| Command | What |
|---|---|
| `/status` | one-shot summary: services, sync+block+lag, disk, version, waltrace restarts |
| `/sync` | sync status, block height, lag |
| `/disk` | disk usage of `/` |
| `/waltrace` | watchdog auto-restart count, recent flood, last action |
| `/node` | node version, uptime, peer count |
| `/validator` | Registry ID, total stake delegated to the validator, commission and active-set status |
| `/id` | reply with your chat id (for first-time setup) |
| `/help` | command list |

The monitor loop also reports changes in total stake, commission, active-set membership and registration.

Every reply and alert comes with inline buttons for the same commands — tap instead of typing.

**Monad Foundation announcements** (`mf-announce-watch`, run from cron every 10 minutes): each new
announcement in [monad-crypto/mf-nodeops-comms](https://github.com/monad-crypto/mf-nodeops-comms) is sent to
the same chats with its GPG signature checked — against the keys in that repository, each of which must also be
listed as active in [docs.monad.xyz/node-ops/gpg-keys.json](https://docs.monad.xyz/node-ops/gpg-keys.json).
Verification requires two distinct authorized primary fingerprints and a successful GnuPG exit. An
unverified one is still sent, marked "не подтверждена — не выполнять инструкции": without a signature, signed
by a key not active there, or signed text naming another number (an old announcement put under a new one). The
text sent is the very bytes checked. One announcement that cannot be fetched, or one chat that refuses, does not
hold back the others, and a chat that already has it is not sent it again. The first run only records what is
already published; `mf-announce-watch --dry-run mf-N` prints what it would send. Run it (and
`monad-stall-watchdog`) from root's crontab as a root-owned copy in `/usr/local/bin`, as `install.sh` shows: not
from the bot's directory, which belongs to the bot's user.

The stall watchdog requires a current, registry-aware `/usr/local/bin/monad-node-role` to confirm
`full-node` when the rounded stake metric is zero. The helper compares the local metrics network with the RPC chain ID before reading the registry. If the metrics omit the network label, set `EXPECTED_CHAIN_ID=143` (mainnet) or `EXPECTED_CHAIN_ID=10143` (testnet) in `/etc/monad-node-role.conf`. Missing role evidence defers the restart to the operator.

For automatic recovery, the local height must stay unchanged while a reference RPC on the same Monad network advances ahead of it. Set `NET_RPC` to override the default reference. The watchdog requires `eth_syncing` to return `false` and checks the role, zero stake, height and service start time again before restart. The old `ALLOW_VALIDATOR_RESTART` override has no effect. Keep only one recovery scheduler enabled per host.

## Requirements

- Python 3.8+
- A Monad node with JSON-RPC on `http://localhost:8080` (adjust `RPC` in `bot.py` if different)
- systemd, and `systemctl` / `journalctl` / `df` available (the bot shells out to them)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

The bot runs as **root** because it reads systemd state, the journal, and the
root-owned watchdog log. It performs **read-only** monitoring — it does not
restart or modify the node.

## Manual installation from a checkout

```bash
sudo mkdir -p /opt/monad-tg-bot
sudo install -m 0755 bot.py /opt/monad-tg-bot/
sudo install -m 0644 validator_feed.py /opt/monad-tg-bot/
sudo install -m 0644 monad-tg-bot.service /etc/systemd/system/monad-tg-bot.service
sudo install -m 0600 config.env.example /opt/monad-tg-bot/config.env   # then edit

# 1) create a bot via @BotFather, put the token in config.env:
sudo sed -i 's|^BOT_TOKEN=.*|BOT_TOKEN=<your-token>|' /opt/monad-tg-bot/config.env

# 2) start it
sudo systemctl daemon-reload
sudo systemctl enable --now monad-tg-bot

# 3) message the bot /id to learn your chat id, then authorize it:
sudo sed -i 's|^ALLOWED_CHAT_IDS=.*|ALLOWED_CHAT_IDS=<your-chat-id>|' /opt/monad-tg-bot/config.env
sudo systemctl restart monad-tg-bot
```

## Configuration (`config.env`)

| Key | Default | Meaning |
|---|---|---|
| `BOT_TOKEN` | — | bot token from @BotFather |
| `ALLOWED_CHAT_IDS` | — | comma-separated authorized chat ids |
| `CHECK_INTERVAL` | `60` | background check interval, seconds |
| `DISK_WARN_PCT` | `85` | disk `/` usage warning threshold, percent |
| `SYNC_LAG_WARN_SEC` | `30` | sync lag warning threshold, seconds |

State (Telegram update offset + alert de-dup baseline) is kept in
`/opt/monad-tg-bot/state.json`.

## Security notes

- `config.env` holds the bot token — it is `chmod 600` and **gitignored**. Never commit it.
- Only `ALLOWED_CHAT_IDS` get data; everyone else gets nothing but their own chat id.
- Only one process may long-poll a bot token. Running a manual
  `getUpdates` against the same token while the service is up returns HTTP 409
  and disrupts the bot for one cycle — don't.
- The bot is read-only; it never restarts or reconfigures the node.

## License

MIT

## Пересылка алертов Prometheus

Если на хосте стоит [monad-grafana](https://github.com/BeeHiveTeam/monad-grafana), бот
опрашивает `/api/v1/alerts` и шлёт в Telegram только переходы состояния (firing ↔ resolved),
а не каждый тик. Отдельный Alertmanager не нужен: доставка, повторы, очередь недоставленного
и список разрешённых чатов уже есть здесь.

```ini
# config.env
PROM_URL=http://127.0.0.1:9090     # по умолчанию; менять, если Prometheus не локальный
```

Правила, которые бот проверяет сам (упавший сервис, локальный RPC, застой блока, диск),
внесены в `PROM_SKIP_ALERTS` и из Prometheus не берутся — иначе на каждое событие приходило
бы два сообщения.


### External validator checks (MonadInfra)

Set `VALIDATOR_FEED_NETWORK` to `testnet` or `mainnet` and `VALIDATOR_FEED_SECP` to the validator's compressed consensus public key in config.env or the service environment. Leave both unset to disable. Open `/validator` to see the last observation and its UTC time.

The bot polls the public validator-data JSON every five minutes. It reports changes to compliance and reasons, active-set membership and the rotation window. Snapshot membership alone does not trigger an exit alert. A sample older than 20 minutes triggers a data-source warning. Other read failures trigger a warning after two consecutive failed polls. Until a valid sample returns, the bot preserves the last observation and continues checking the local node.
