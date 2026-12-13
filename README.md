# 15-minute crypto opportunity scanner

This Discord bot watches Kalshi’s `KXBTC15M` and `KXETH15M` contracts using public market data. It sends near-ATM mean-reversion fades to `#15min-alter` and late-window strike breakouts to `#15min-lotto`. Both strategies are alert-only. The fade journal’s **Log Entry** button saves a fill you report yourself.

Members with access to the alert channels can follow and paper-test the signals there. Slash commands and journal buttons are restricted to the Discord user named by `DISCORD_USER_ID`. To test the software independently, clone it and run the fixture tests in [Verify the installation](#verify-the-installation). Those tests work without a Discord token.

## Set up Discord

1. Open the [Discord Developer Portal](https://discord.com/developers/applications), create an application, open **Bot**, and generate a bot token. Put the token in your local `.env` file when you reach the install step. Keep it private.
2. In **Installation**, enable **Guild Install**. Select the `bot` and `applications.commands` scopes. Grant **View Channel**, **Send Messages**, **Embed Links**, and **Read Message History**. Use the installation link to add the bot to your server. A regular text channel is sufficient. Check the channel’s permission overrides if it is private.
3. Leave the privileged **Presence**, **Server Members**, and **Message Content** intents off. Slash commands and buttons use Discord interactions. The client enables the standard Guilds intent in code. [Discord application commands](https://docs.discord.com/developers/docs/interactions/slash-commands)
4. In the Discord client, enable **User Settings → Advanced → Developer Mode**. Right-click the alert channel and choose **Copy Channel ID**. Right-click your own profile and choose **Copy User ID**. The configured user owns the commands, alert decisions, and journal.

## Install and run

On the computer that will run the scanner, clone the repository and enter its folder. If you already have the bot in Discord and are moving it to another PC, follow [Move an existing bot to another Windows PC](#move-an-existing-bot-to-another-windows-pc) after cloning.

```sh
git clone https://github.com/tahaarif3/Crypto-Deriv.git
cd Crypto-Deriv
```

Use Python 3.11 or newer. Run the following from the project directory. Linux and WSL users can use a virtual environment on the Linux filesystem.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp -n .env.example .env
chmod 600 .env
```

On Windows, use PowerShell.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Edit `.env` and fill in `DISCORD_BOT_TOKEN`, `DISCORD_ALERT_CHANNEL_ID`, and `DISCORD_USER_ID`. Set `ROBINHOOD_GOLD_ENABLED` to your fee tier. Kalshi and Coinbase require no account keys. On Windows, the bot creates its database at `%LOCALAPPDATA%\crypto-scanner\scanner.sqlite3`. Linux and WSL use `~/.local/state/crypto-scanner/scanner.sqlite3` or the configured `XDG_STATE_HOME`. Set `DATABASE_PATH` to override this location with a writable local path.

To enable lotto alerts, create a second text channel, grant the bot **View Channel**, **Send Messages**, and **Embed Links**, and copy its ID to `DISCORD_LOTTO_CHANNEL_ID` in the same environment file. Restart the bot after changing a destination. A blank or invalid lotto ID, or one matching the fade channel, disables lotto delivery.

For [15-minute CSV exports](#15-minute-csv-exports), set `DISCORD_DATA_CHANNEL_ID` to a separate text channel where the bot can **View Channel**, **Send Messages**, and **Attach Files**.

```bash
.venv/bin/python bot.py
```

On Windows, run `.\.venv\Scripts\python.exe bot.py`. After command sync, open `/status` in Discord and then `/scan`. `/scan` gives a decision and reasons even when no alert qualifies. A fresh installation starts with an empty journal. Press Ctrl+C to stop the foreground process.

## 15-minute CSV exports

Create a channel such as `#15min-data`, copy its numeric ID into `DISCORD_DATA_CHANNEL_ID` in `.env`, restart the bot, and check **15-minute CSV exports** in `/status`. Grant **View Channel**, **Send Messages**, and **Attach Files** there. A blank or invalid ID or one matching either alert channel disables recording and uploads. The recorder runs independently of the alert switches.

After each UTC quarter-hour the bot posts a price summary with a two-row CSV, one row each for BTC and ETH. For example, `BTC-ETH_2026-12-13_1400-1415_UTC.csv` covers 14:00 up to but excluding 14:15 UTC. The CSV includes the window times, coin, start and end prices in USD, dollar change, percentage change and direction. Direction is **Up**, **Down** or **Flat** based on the unrounded price difference.

Prices come from the Coinbase BTC-USD and ETH-USD ticker streams. These are spot movements and can differ from official contract settlement. The bot uses the first trade observed in the opening 15 seconds and the last trade in the closing 15 seconds, by exchange timestamp. A trade exactly at 14:15 belongs to the next window. Delivery waits 15 seconds after the close for late ticks. If either boundary is missing, the missing price, change and direction show `N/A`. This can happen on a mid-window start or a feed outage.

SQLite keeps the boundary prices and Discord delivery IDs across restarts. The bot retries failed uploads after 60 seconds. It records no tick-by-tick archive and does not backfill downtime. The first partial window may have missing prices.

## Adding a strategy

The six shared modules are [bot.py](bot.py) for startup and Discord commands, [market.py](market.py) for feeds and recording, [config.py](config.py) for settings, [database.py](database.py) for persistence, [fees.py](fees.py) for pricing and sizing, and [alerts.py](alerts.py) for Discord delivery.

1. Add one file under `strategies/`. [lotto.py](strategies/lotto.py) shows a strategy that evaluates the latest snapshot. [fade.py](strategies/fade.py) also tracks changes between polls.
2. Give its delivery object a unique `name`, a synchronous `on_poll(snapshot, now)` method, and a `workers()` method returning background coroutines. Keep polling free of I/O. Handle slow work like Discord sends in workers.
3. Instantiate it in `ScannerBot.__init__` and add it to `self.strategies`. Configure its channel, cooldowns and any commands it needs. All strategies share one set of feeds. Add fixture tests under `tests/`.

## Move an existing bot to another Windows PC

1. On the **new PC**, open PowerShell in the cloned repository. Prepare the environment and run the tests while the old PC continues scanning.

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv\Scripts\python.exe -m unittest discover -s tests -q
   New-Item -ItemType Directory -Force -Path (Join-Path $env:LOCALAPPDATA 'crypto-scanner') | Out-Null
   ```

2. On the **old PC**, stop all running copies of this scanner. Copy the active `.env` privately to the new PC and transfer a final SQLite backup. The database holds both scanners' alert history, the journal, and settings. To make the backup using bundled Python on Windows, run the following in PowerShell. The example uses the default database location and prompts for a new backup filename on your private drive. If you set `DATABASE_PATH`, use the actual source file instead.

   ```powershell
   $sourceDb = Join-Path $env:LOCALAPPDATA 'crypto-scanner\scanner.sqlite3'
   $backupDb = Read-Host 'Full path for a new backup file, e.g. E:\scanner.sqlite3'
   if (Test-Path -LiteralPath $backupDb) { throw 'Choose a new backup filename.' }
   @'
   import sqlite3, sys
   from contextlib import closing
   from pathlib import Path
   source = Path(sys.argv[1]).resolve(strict=True)
   with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as old:
       with closing(sqlite3.connect(sys.argv[2])) as backup:
           old.backup(backup)
   '@ | py -3 - $sourceDb $backupDb
   ```

3. On the **new PC**, put the private `.env` and the backup named `scanner.sqlite3` in `%LOCALAPPDATA%\crypto-scanner` under your Windows account. If the transferred `.env` sets `DATABASE_PATH`, point it to this restored file. Keep these files outside the Git checkout.

4. In PowerShell, starting in the cloned repository, run the bot from the folder containing its private settings.

   ```powershell
   $project = (Get-Location).Path
   Set-Location (Join-Path $env:LOCALAPPDATA 'crypto-scanner')
   & "$project\.venv\Scripts\python.exe" "$project\bot.py"
   ```

   Wait for `Connected as`, then check `/status` in Discord using the configured user. The same bot and channels are available from the new host. Keep this single instance running and the host awake and online.

## Commands and journal

| Command | What you get |
| --- | --- |
| `/scan` | Current BTC and ETH markets, quotes, depth, and the qualifying **fade** setup or rejection reasons. |
| `/lotto` | Private preview in the lotto channel. Shows which breakout gates pass or why each coin is waiting. |
| `/status` | Feed and bot health, alert settings and CSV delivery status. |
| `/log` | Record an actual or paper fill. Supply the coin, side, full-contract quantity, and entry price in cents. Add a sale price or settlement outcome to log an already completed position. |
| `/history` | Recent trades and their IDs, including open and partially closed positions. Set `limit` to change the row count. |
| `/pnl` | Validation progress toward 100 completed trades and results under the recorded, standard, and Gold fee tiers. |
| `/summary` | Activity and results for the current Eastern calendar day. |
| `/config` | View or change the fade scanner’s minimum divergence, risk ceiling, entry band, and alert toggle. |

**A manual example.** Suppose an ETH Down setup arms at 29¢ and later qualifies at 47¢. If you record a fill of 4 contracts at 47¢, the standard model gives an all-in cost of $1.96. A 64¢ exit for all 4 has $0.68 gross profit and **+$0.52** net after $0.16 in fees. For a split exit, use `/log` with the existing `trade_id`, a quantity of 2 and an exit price of 64¢. Later record the settlement of the remaining 2 with the same ID. The journal counts one completed trade after the last leg closes. Select **Skipped** to record a passed signal. Skips and unfilled alerts stay outside the win-rate denominator.

The entry modal is optional. For a fill made independently of an alert, start with `/log`. Enter prices in **contract cents**, e.g. `26` for $0.26. Enter a winning or losing settlement for the side you held. Each separately recorded sale is treated as one fill order for fee rounding. Use a separate database if you want to keep simulated and actual results in different samples.

## What qualifies

The scanner polls both active series every 2.5 seconds and schedules discovery at UTC quarter-hours. It accepts `open_time <= now < close_time` and requires matching BTC and ETH windows. Empty markets during handover or Thursday’s 3–5 a.m. Eastern maintenance suppress signals. REST failures and WebSocket disconnects use exponential backoff. Missing or stale books or spot ticks suppress signals until fresh data arrives. Kalshi supplies the strike and volume. Coinbase supplies each coin’s spot proxy. The settlement reference is the contract’s CF Benchmarks 60-second average. [Kalshi market data](https://docs.kalshi.com/getting_started/quick_start_market_data) · [Coinbase ticker channel](https://docs.cdp.coinbase.com/exchange/websocket-feed/channels) · [Example contract settlement terms](https://robinhood.com/us/en/prediction-markets/crypto/events/btc-up-or-down-15-minutes-mar-09-2026-839ad837/)

| Default gate | Rule |
| --- | --- |
| Arm | A positive target move arms Down (No), a negative move arms Up (Yes). The target must stretch at least 0.045% for ETH or 0.050% for BTC. Its passive quote must be 24–33¢. The anchor stays within ±0.025% of strike with a 42–58¢ same-side bid at least 12¢ above the target quote. This observation stores the ticker pair, side, time, and prices without pinging. |
| Market quality | Volume must reach 25,000 BTC and 2,500 ETH contracts in the matching window. A synchronized same-direction move beyond 0.035% blocks the setup. A rollover or missing feed clears the arm. After a restart the bot must observe a new cheap divergence. |
| Clock and price | Entries are eligible with 4:00–13:30 remaining, inclusive. From 10:00 through 6:30 and from 6:30 down to 4:00, the OTM price floor is 35¢. Every entry also requires a subsequent passive quote in the stricter 42–52¢ zone and spot closer to strike than at arming. Below 4:00 all entries stop. |
| Velocity and anchor | A Down alert requires two consecutive decreases in completed five-second target closes while the anchor stays below its strike and within its tolerance. An Up alert requires two increases with the anchor above strike. Missing five-second intervals or a latest target tick against the confirmed move veto the alert. Spot is sampled from Coinbase trade timestamps. |
| Execution and depth | Use the target-side bid for spreads below 2¢, or improve it by 1¢ at 2¢. Spreads above 2¢ block entry. Displayed depth at the best bid on the side being purchased must cover the **entire** hypothetical exit size. |
| Size and value | Size to the all-in budget, including entry fees. The default $2.50 cap fits four full contracts at 42–52¢. Both the modeled settlement EV and the hypothetical net sale at the anchor bid must be positive. |
| Cooldown | One alert per coin per quarter-hour, with one exception for an opposite setup that first appears strictly more than four minutes later. A continuously qualifying early reversal must clear and reappear. SQLite preserves the cooldown across restarts. |

Each implied ask is 100¢ minus the opposite side’s highest bid. Depth is measured in contracts and can be fractional. Displayed bids can change before an exit. [Kalshi order book format](https://docs.kalshi.com/getting_started/orderbook_responses)

`/config` can tighten the entry band within 42–52¢. `min_divergence_cents` applies at arming. The current gap may shrink as the target recovers. Old 18–34¢ entry overrides in SQLite and old environment files become arming bounds on startup. The original environment defaults of 3¢ spread and 390 seconds remaining upgrade to 2¢ and 240 seconds, respectively. Percent settings are in percentage points, so `0.045` means 0.045%. See [.env.example](.env.example).

The bot reserves each alert in SQLite before contacting Discord. A confirmed rejection allows a retry while the setup still qualifies. An ambiguous delivery timeout keeps the reservation, so an interrupted send can cost one alert. Old alert buttons continue to work after restart.

## Late-window pin-to-breakout

The lotto scanner uses the same live books and Coinbase spot feed. It evaluates both coins as potential targets every polling round during the final **2:30 through 0:45**, inclusive. It has its own alert history and runs independently of fade arming, risk settings, and cooldowns.

| Gate | Lotto rule |
| --- | --- |
| Contract | Look for Yes when spot is below strike, or No when spot is above. The executable ask must be 10–20¢, the spread at most 2¢, and the spot-to-strike distance 0.03–0.06%, inclusive. |
| Target momentum | Four consecutive five-second closes must show three moves toward strike. The latest tick must still support the move, and the observed pace must be fast enough to cover the remaining distance before expiry. |
| Paired coin | The anchor must hold a recent crossing, be advancing on the confirming side of strike, or be approaching strike in the same direction with five seconds or less to cross at its observed pace. BTC confirms ETH and ETH confirms BTC. |
| Delivery | The dedicated channel gets at most one alert per contract ticker and side, including across restarts. The embed shows both books with best bid and ask sizes, an exact window clock, and a hypothetical settlement plan. |

The plan budgets **$2.40 including estimated entry fees** and limits the modeled lot to the whole contracts available at the best ask. At a 16¢ ask with sufficient depth on the standard fee tier, 13 contracts cost $2.08 plus $0.26 in fees. A $1 settlement returns $13.00 for **+$10.66 net**. A $0 settlement loses **$2.34**. The quoted contract pays **6.25×** its 16¢ price at winning settlement, before fees. The plan has no stop-loss. If spot crosses early, the optional split sells six contracts at 50–55¢ and holds seven through settlement. A Coinbase tick crossing strike can confirm momentum, while the contract’s final settlement depends on its specified reference average.

## Fees and exit estimates

For quantity `C` and price `P` in dollars, the model charges `$0.01 × C` in exchange and clearing fees per executed order. Commission is `min($0.01 × C, round_up_to_cent(k × P × (1 − P) × C))`, with `k = 0.05` for Gold and `0.10` for standard. The calculator uses decimal arithmetic, applies the cap per order, and models settlement at $1 or $0 with zero closing fee. Compare logged estimates with the fees on your actual fills. [Robinhood event contract commissions](https://robinhood.com/us/en/support/articles/robinhood-event-contracts/)

The fade scanner’s settlement EV check uses the anchor’s current same-side bid in dollars as a proxy for the target side’s settlement probability. On a modeled position of `N` contracts, EV in dollars is `N × anchor_bid_dollars − all_in_entry_cost`. A second check models selling all contracts at that anchor bid and deducts both order fees. This is a cross-asset valuation assumption. The anchor price does not establish the target’s actual settlement probability or the chance of filling the scalp exit.

The alert shows full exits at +16¢ through +19¢ and a half exit at +17¢ with the remainder held to settlement. The stop distance in cents is `ceil(1 + target_spread_cents + 6 × clamp((seconds_remaining − 240) / 570, 0, 1))`. Subtract that distance from entry to get the modeled stop at the time of the alert. At a 47¢ entry with a 2¢ spread, the stop tightens from 38¢ with 13:30 remaining to 41¢ with 8:45 remaining and 44¢ at 4:00. The displayed loss assumes a fill at the stated price. A failed exit can lose the full all-in cost. Losing the anchor's directional confirmation invalidates the spot setup.

## Run in the background on Linux or WSL

For **tmux**, start `tmux new -s crypto-scanner` in the project directory, then run `.venv/bin/python bot.py`. Detach with Ctrl+B, then D. Reattach with `tmux attach -t crypto-scanner`. The host and WSL distribution must stay running for continuous scanning.

For **systemd**, use a Linux installation or WSL distribution with systemd enabled. Stop any foreground or tmux instance first. The following user service assumes the app, `.env`, and Linux virtual environment are in `~/crypto-scanner`. Adjust both paths if you installed elsewhere. Save this as `~/.config/systemd/user/crypto-scanner.service`, creating the directory if needed.

```ini
[Unit]
Description=Kalshi 15-minute opportunity scanner

[Service]
Type=simple
WorkingDirectory=%h/crypto-scanner
ExecStart=%h/crypto-scanner/.venv/bin/python -u bot.py
Restart=on-failure
RestartSec=10
KillSignal=SIGINT
UMask=0077

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now crypto-scanner
journalctl --user -u crypto-scanner -f
```

For startup before login on a Linux host, enable lingering with `loginctl enable-linger "$USER"`. To stop the service, run `systemctl --user stop crypto-scanner`. To back up the journal, stop the bot cleanly and copy the SQLite database, or use SQLite’s online backup command against the running database.

## Verify the installation

Run `python -m unittest discover -s tests -v` with the virtual environment active. The automated tests use local fixtures and temporary databases and require no credentials. `/status` and `/scan` check the installed bot’s connection to the live services. If slash commands are missing, check the application installation scopes and command sync logs. If `/scan` shows stale data, check the host clock and outbound connectivity to Kalshi and Coinbase. If commands work but alerts fail, check the configured channel ID, channel permissions, `/config`, and the rejection reasons in `/scan`.
