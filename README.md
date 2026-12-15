# Dual-mode Kalshi crypto scalp scanner

One Discord scanner watches `KXBTC15M`, `KXETH15M`, `KXSOL15M` and `KXXRP15M`. **SURGE** alerts go to **#15min-scalp**. **FLIP** runs silently for paper testing. The scanner uses public data and cannot place orders, manage stops or observe account balances. Prices and the window clock are a snapshot at alert time. A posted alert stays in the channel even when the setup changes.

Anyone with channel access can read the alerts. The configured Discord owner controls slash commands and journal buttons. Test the logic offline with [the test suite](#verify-the-installation).

## How signals qualify

The bot polls Kalshi in parallel on a 2.5-second schedule, subject to network delay and rate limits. Each coin has its own [Coinbase trade and heartbeat stream](https://docs.cdp.coinbase.com/exchange/websocket-feed/channels). A missed trade ID or reconnect restarts that coin’s warm-up. Allow at least a minute for the first complete lookback.

The favored side is Yes when Coinbase spot is at or above the strike and No below it. The bot accepts 15-minute contracts with `strike_type=greater_or_equal`. The CF Benchmarks average over the final 60 seconds determines settlement. Ties resolve Yes. Coinbase is a real-time proxy and may differ from the settlement index.

| Mode | Time remaining, inclusive | Favored ask | Required confirmation |
| --- | --- | --- | --- |
| FLIP | 02:00–12:30 | 45–58¢ | A close on the opposite side, then two consecutive five-second moves in the new direction, both closing past strike |
| SURGE | 03:30–11:30 | 60–75¢ | Spot at least 0.05% past strike, three consecutive five-second moves away from strike and a 30-second move in the same direction |

Confirmations use completed UTC five-second intervals with actual trades. The 30-second change uses the last trade at or before the start of that lookback. Each asset qualifies independently. Simultaneous signals rank by narrowest spread, then strongest direction-adjusted 30-second percentage change to compare coins of different prices.

- The [best bid and implied ask](https://docs.kalshi.com/api-reference/market/get-market-orderbook) each need at least $250 of depth, calculated as price in dollars times available contracts on that side. The maximum spread is 2¢ for BTC/ETH and 3¢ for SOL/XRP.
- The 60-second high minus low includes individual trades. It must cover the estimated spot shift for a 14¢ gain from the maker price. This is a sensitivity model. For maker price `p` in dollars, the shift is `RMS(5s dollar changes) × sqrt(seconds left / 5) × (Φ⁻¹(p + 0.14) − Φ⁻¹(p))`, using the standard normal quantile. Quiet intervals can carry forward a price for the volatility estimate only. This assumes fixed volatility and cannot establish a positive expected return.
- SQLite reserves at most one Discord alert per coin and contract close, regardless of direction, and four across all coins in a rolling 900 seconds. A fresh check before the Discord request rejects changed prices, expired confirmations and failed gates. A definite rejection frees the slot. A network failure with an uncertain outcome retains it conservatively, including across restarts.
- The first qualifying FLIP per coin and window is recorded independently, even if alerts are paused. It cannot use a Discord alert slot, send a ping or create a journal trade. A later SURGE in that same window is still eligible. Opening `/scan` only previews the current snapshot.

### Hypothetical execution

The maker price is the bid plus 1¢ at spreads of at least 2¢, otherwise the bid. A 1¢ spread also shows a separately sized sweep at the ask. The default cap is **$2.50** per setup, configurable from $2 to $5. Whole-contract sizing covers the full premium plus an entry fee allowance.

The alert budgets `0.07 × P × (1 − P)` dollars for each contract on each executed side, rounded up to a whole cent. At 50¢, 1.75¢ becomes 2¢. The same conservative allowance applies to the maker estimate. Actual maker charges and multi-contract rounding can differ. See the [Kalshi fee schedule](https://kalshi.com/docs/kalshi-fee-schedule.pdf).

The target is maker +15¢ capped at 88¢. The stop is maker −10¢ or an immediate exit if spot crosses back. Only below 04:00, while spot holds beyond strike, the optional split sells half at target and holds half for settlement. An odd size is reduced by one for that plan. Fills and stop prices are uncertain. The session stop after three consecutive losses or a 5% daily drawdown is a reminder for the trader. The scanner has no access to actual losses or equity.

## Set up Discord

1. Open the [Discord Developer Portal](https://discord.com/developers/applications), create an application, open **Bot**, and generate a bot token. Put the token in your local `.env` file when you reach the install step. Keep it private.
2. In **Installation**, enable **Guild Install**. Select the `bot` and `applications.commands` scopes. Grant **View Channel**, **Send Messages**, **Embed Links**, and **Read Message History**. Use the installation link to add the bot to your server. A regular text channel is sufficient. Check the channel’s permission overrides if it is private.
3. Leave the privileged **Presence**, **Server Members**, and **Message Content** intents off. Slash commands and buttons use Discord interactions. The client enables the standard Guilds intent in code. [Discord application commands](https://docs.discord.com/developers/docs/interactions/slash-commands)
4. In the Discord client, enable **User Settings → Advanced → Developer Mode**. Create a regular text channel named **15min-scalp**. Right-click the server and choose **Copy Server ID**, or right-click the channel and choose **Copy Channel ID**. Right-click your own profile and choose **Copy User ID**. The configured user owns the commands, alert decisions, and journal.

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

Set `DISCORD_BOT_TOKEN`, `DISCORD_USER_ID` and one or both routing keys in `.env`.

- `DISCORD_GUILD_ID` enables discovery of exactly one **#15min-scalp** text channel in that server. Creating the channel later requires no restart.
- `DISCORD_SCALP_CHANNEL_ID` pins the destination to an ID. The channel must still have the exact name and match the server if specified. Missing access, a wrong name or an ambiguous lookup pauses delivery. No other destination is used.

For upgrades, replace the prior channel variables with the new route and restart one bot instance. Back up the database first. The migration keeps historical alerts, fills, collection data and a saved pause. Previous strategy thresholds are ignored. On Windows, the default database is `%LOCALAPPDATA%\crypto-scanner\scanner.sqlite3`. Linux and WSL use `~/.local/state/crypto-scanner/scanner.sqlite3` or the configured `XDG_STATE_HOME`. Set `DATABASE_PATH` to use a writable local path.

```bash
.venv/bin/python bot.py
```

On Windows, run `.\.venv\Scripts\python.exe bot.py`. After command sync, open `/status` in Discord and then `/scan`. `/scan` gives a decision and reasons even when no alert qualifies. A fresh installation starts with an empty journal. Press Ctrl+C to stop the foreground process.

## Automatic paper performance

### Discord recaps

Create a standard text channel named **#15min-performance** in the same server as **#15min-scalp**. Allow the bot to view the channel, send messages and embed links. Read Message History lets it recover a receipt after an interrupted send. It discovers the channel automatically. Check `/status` to verify the destination. Missing or duplicate channels pause recaps without affecting alerts.

At 30 seconds past each quarter hour, the bot posts one silent recap if the completed contract window had a confirmed Discord alert. The recap shows each simulated maker entry, outcome, estimated net after fees, and running Eastern-day results through that window. It uses the baseline with zero added entry delay. No members are tagged. Pending results update in place. Paper-only FLIPs, manual journal records and private scans never trigger a recap.

The bot remembers message IDs across restarts. If the channel is temporarily unavailable it can catch up on the latest completed window until the next recap is due. The first run starts with the current window. No archive of old alerts is posted.

### Private reports

Use `/performance` for today's confirmed alerts, `period:yesterday` for the prior Eastern calendar day or `period:week` for today plus the preceding six dates. Select a `delay` of 0, 2, 5 or 10 seconds. Set `export:true` for a private CSV of all scenarios, including timestamps and dollar estimates. Every delay replays the same signal independently. Never sum scenarios as separate orders. The existing `/pnl` command remains the manual journal.

| Discord command | What it shows |
| --- | --- |
| `/performance period:yesterday delay:5` | Confirmed Discord signals from yesterday with a five-second delay before placing the simulated maker order |
| `/performance period:week scope:paper` | Only the silent FLIP signals from the past seven Eastern dates |
| `/performance period:week export:true scope:alerts` | All delays and available exit rules for the week's confirmed messages, including older FLIPs that actually posted |

The first target, price stop or strike recross is recorded even when a corresponding entry was missed. The profitability denominator is **closed hypothetical fills**. A win has positive net P&L after estimated fees. Unfilled, pending and unknown outcomes are shown separately. A correct settlement prediction is a different metric.

The tracker uses the maker price and contract count at Discord delivery or at first detection for a paper FLIP. It looks for a trade through the limit, sufficient accumulated sell volume at it, or an ask with sufficient size at or below it after the delay. Entry expires at the first exit trigger or the mode's remaining-time cutoff. Neither prints nor displayed liquidity prove queue priority or an actual fill. A gap through a resting limit can trigger a stop on the same print.

The baseline uses the published target (+15¢ capped at 88¢), −10¢ stop and immediate strike recross. It models full exits. Targets require a trade through, sufficient buyer volume or a bid covering the order. Stops and recrosses use the next observed executable bids or sell prints including slippage. A missing exit price stays unknown. Open positions at expiry use the official result once available. Entry and sale use the same conservative Kalshi fee allowance as the alert, with no sale fee on settlement.

The background worker reads [public Kalshi trades](https://docs.kalshi.com/api-reference/market/get-trades) with a publication delay and retries incomplete pages. SQLite stores the replay cursor, unfinished trade history and outcomes across restarts. A compact 14-day Coinbase log retains intra-bar strike transitions and real five-second closes. Older alerts can use archived observations or available five-second snapshots. Coverage labels flag estimates and spot gaps. A delay comparison on sampled data cannot reliably distinguish moves between samples. No trading account is connected.

### Phase 2 exit comparisons

New signals get seven paper scenarios at each of the four delays. Each comparison uses the same signal IDs and a single delay. Older deliveries remain in the baseline totals and are excluded from the comparison. Each rule can cancel an unfilled order at a different time, so check the fill and pending counts next to each result.

| Rule | Change from the baseline |
| --- | --- |
| Baseline | +15¢ target, −10¢ stop, immediate strike recross |
| Two 5s closes | Require two consecutive completed five-second closes on the wrong side of strike. Skip partial bars at detection and reset after missing bars. The price stop still applies immediately. |
| Target +10¢ or +20¢ | Change the target only. All targets are capped at 88¢. |
| Stop −5¢ or −15¢ | Change the price stop only. |
| Hold to settlement | Use baseline fills and hold the full size to Kalshi's official binary result. No sale fee applies. |

These comparisons do not change SURGE entry or exit instructions. Open simulations stay pending while waiting for a result. A voided market or an official result still missing after 24 hours leaves unresolved fills unknown.

## Collecting ML data

The bot records BTC, ETH, SOL and XRP independently of alert delivery. Use `/status` to check how many completed windows and official results were saved per coin in the past 24 hours. It also shows how recently the database received a five-second snapshot for each asset, even when alerts are paused.

Run commands from the repo root with the installed virtual environment. On Windows use `.venv\Scripts\python.exe` in place of `.venv/bin/python`. The standalone collector uses public market data and needs no Discord credentials. It reads the same `DATABASE_PATH` and `KALSHI_BASE_URL` as the bot.

```bash
.venv/bin/python -m ml.collect live
.venv/bin/python -m ml.collect status
.venv/bin/python -m ml.collect backfill --days 30
.venv/bin/python -m ml.collect backfill --start 2026-12-01 --end 2026-12-02
```

- **Live** runs until Ctrl+C. Add `--seconds 60` for a short test. The Discord bot already runs these workers by default. Use one live collector per database. If running standalone alongside Discord, set `ML_COLLECTION_ENABLED=false` in the bot's environment.
- **Status** prints label counts and usable observations by coin and source. `missing_contract_slots` counts absent quarter-hour contracts between the first and last recorded windows, including exchange breaks. `paired_history_at_5m` counts windows with labeled BTC and ETH markets and usable one-minute candles ending exactly five minutes after opening. `all_assets_history_at_5m` applies the same test to all four assets in the same quarter-hour. The time fields are Unix seconds.
- **Backfill** imports completed UTC quarter-hours in the range from start up to but excluding end. The default end is the most recent completed quarter-hour. The collector saves batches and can rerun an overlapping range to repair missing candles. It queries both [recent and archived Kalshi data](https://docs.kalshi.com/getting_started/historical_data) as needed. Archived periods can take longer because they use individual contract requests. For experiments, set an alternate file before the subcommand, e.g. `python -m ml.collect --database research.sqlite3 backfill --days 1`.

### Dataset

Use **`/dataset` in Discord** to download the last 24 hours as a private CSV. Select `days` to export 1–30 days. Each completed UTC quarter-hour contributes up to four rows, one per coin. A full day is 96 windows per coin, or 384 rows. Each coin can be recorded even if another coin has missing candles.

Each row gives the start and end time, USD open, high, low and close, the high and low relative to the open, and the close direction (`up`, `down` or `flat`). For cross-asset comparisons, `spot_change_pct` is 100 × (close − open) / open and `spot_range_pct` is 100 × (high − low) / open. A value of 0.05 means 0.05%. The open and close are the first and last Coinbase trades in the interval. The Kalshi ticker, strike, official YES/NO result and expiration value are separate columns. Unavailable values stay blank. A finalized contract can settle differently from the Coinbase move. [Coinbase product candles](https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-candles) · [Kalshi market fields](https://docs.kalshi.com/api-reference/market/get-markets)

On first startup for each coin, the recorder requests the last 24 hours of completed candles. To extend earlier history, use the backfill command above with a UTC start time. Upgrades retain the existing observations. Historical imports cannot reconstruct past five-second books. It saves its coverage start in SQLite and checks for missing intervals after restarts. For a CSV of the full recorded history, run the following from the repository with the collector's `DATABASE_PATH`. The export reads the `spot_window_dataset` view and includes only public market data.

```bash
.venv/bin/python -m ml.export_windows > crypto-15min-windows.csv
```

The same database also holds the underlying observations. Spot prices are in USD and contract quotes are in cents.

- `markets` stores each ticker, coin, window, strike and status. A background task checks closed contracts every 30 seconds. Only finalized Kalshi YES/NO results are labels. The official expiration value is stored separately from Coinbase spot. Unresolved contracts are checked again after restart.
- `snapshots` stores one row per ticker, source and time bucket. `live_5s` samples the latest Coinbase ticker and Kalshi book every five seconds. It includes the latest trade size and side, rolling 24h Coinbase volume, spot bid/ask, contract bids/asks, spread, best bid depths, cumulative market volume and open interest when supplied. New live rows also store the high minus low of individual spot trades over 60 seconds (`spot_range_60s_usd`) and the signed 30-second move (`spot_change_30s_usd`). They remain empty for old rows, warm-up and missing data. Missing active contracts leave gaps. The recorder flags stale inputs, missing prices and invalid quotes in `quality`.
- `history_1m` combines [Coinbase minute candles](https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-candles) with [Kalshi minute candles](https://docs.kalshi.com/api-reference/market/batch-get-market-candlesticks). Both are aligned to minute **end**. Per-minute volumes are separate from cumulative or 24h fields. Historical depth and tick-level details stay null. Missing minutes are flagged and never filled using later prices.

For a five-minute forecast use only observations with `observed_at <= open_ts + 300` and `quality = 'ok'`. Live `bucket_ts` rounds down and can precede the actual sample, so filter on `observed_at`. Live `book_ts` is the time recorded for that asset’s order book request. Historical timestamps describe candle boundaries, without a guarantee of publication latency. Historical and live rows can coexist for one ticker. Choose a single source per example, keep coins from the same window together in chronological splits, and reserve results, expiration values and settlement times for evaluation.

## Five-minute model features

Run [ml/features.py](ml/features.py) alongside the collector. It opens SQLite read-only and writes a separate, Git-ignored CSV under `Private/`. Run it again to refresh the export.

```bash
.venv/bin/python -m ml.features
.venv/bin/python -m ml.features --source live_5s --include-unlabeled
.venv/bin/python -m ml.features --pair SOL XRP
```

The default pair is BTC and ETH. Its default file is `Private/features_history_1m.csv`. Select any two distinct coins with `--pair`. For example, `--pair SOL XRP` writes `Private/features_history_1m_sol_xrp.csv` with the indicator `is_xrp`. The second command writes `Private/features_live_5s.csv` when at least one complete pair is available. Use `--database PATH` or `--output PATH.csv` to override the paths.

Each window contributes two rows in chronological order. Use only the columns returned by `feature_columns(pair)` as model inputs. The five metadata columns are `open_ts`, `asof_ts`, `coin`, `ticker` and `source`. The target `label_yes` is 1 for a finalized YES, 0 for a finalized NO and blank for an unresolved contract when explicitly included. Keep both coins from a window in the same train or test partition.

The builder samples minutes 1 through 5. Historical checkpoints use the exact candle end. Live checkpoints use a fresh observation at or before the mark, at most five seconds old, with additional spot and book freshness checks. A missing checkpoint for either coin excludes the pair. The CLI reports skipped windows. Verify historical publication delays separately before simulating fills.

| Inputs | Definition |
| --- | --- |
| Asset and time (4) | Indicator for the second coin (ETH by default), sine and cosine of UTC time of day, weekend indicator |
| Spot and strike (9) | Distance from strike, 1-, 3- and 4-minute returns, change in successive returns, population standard deviation of four returns, high-to-low range of sampled prices, fraction on the YES side and crossing count between samples. Price changes use basis points (100 bps = 1%). |
| Kalshi (7) | YES midpoint on a 0–1 scale, spread and 1- and 4-minute midpoint changes in cents, log(1 + open interest), log(1 + four-minute volume) and last minute's volume share. Volume sums minutes 2–5 for history and uses cumulative differences for live. |
| Paired coin (6) | Other coin's strike distance and 1-minute return, target minus peer 3-minute return, agreement on strike side, correlation of four paired returns and target minus peer YES midpoint. Constant return series and zero-volume shares produce zero. |

## Move an existing bot to another Windows PC

1. On the **new PC**, open PowerShell in the cloned repository. Prepare the environment and run the tests while the old PC continues scanning.

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   .\.venv\Scripts\python.exe -m unittest discover -s tests -q
   New-Item -ItemType Directory -Force -Path (Join-Path $env:LOCALAPPDATA 'crypto-scanner') | Out-Null
   ```

2. On the **old PC**, stop all running copies of this scanner. Copy the active `.env` privately to the new PC and transfer a final SQLite backup. The database holds alert history, the journal, and settings. To make the backup using bundled Python on Windows, run the following in PowerShell. The example uses the default database location and prompts for a new backup filename on your private drive. If you set `DATABASE_PATH`, use the actual source file instead.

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

   Wait for `Connected as`, then check `/status` in Discord using the configured user. The same bot and channel are available from the new host. Keep this single instance running and the host awake and online.

## Commands and journal

| Command | What you get |
| --- | --- |
| `/scan` | Private preview of the four live contracts, rejection reasons and eligible prices. It never reserves a slot or sends an alert. |
| `/performance` | Private daily or weekly results for confirmed alerts or silent FLIPs, with simulated maker fills, exit comparisons, fees, net results and entry delays. |
| `/status` | Channel readiness, spot and book freshness, 60-second range, 30-second change, saved windows, results and snapshot age per coin. |
| `/dataset` | Private CSV of the last 1–30 days of completed BTC, ETH, SOL and XRP windows, price changes, ranges and settlement results. |
| `/log` | Record an actual or paper fill. Supply the coin, side, full-contract quantity, and entry price in cents. Add a sale price or settlement outcome to log an already completed position. |
| `/history` | Recent trades and their IDs, including open and partially closed positions. Set `limit` to change the row count. |
| `/pnl` | Validation progress toward 100 completed trades and results under the recorded, standard, and Gold fee tiers. |
| `/summary` | Activity and results for the current Eastern calendar day. |
| `/config` | View the rules, set `max_risk_usd` or toggle `alerts_enabled`. Saved values override the environment on restart. |

The **Log Entry** button and `/log` record owner-reported paper or manual fills for all four coins. The journal retains the original Robinhood Standard/Gold fee model for consistency with prior records. `ROBINHOOD_GOLD_ENABLED` only affects that journal. Use the Kalshi estimates in the alert for the hypothetical scalp plan.

For a split exit, use `/log` with the existing `trade_id`, the quantity sold and the exit price in cents. Record the remaining settlement with the same ID. Only closed positions contribute to journal win rate. **Skipped** records a passed signal.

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
