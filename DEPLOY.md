# Deploying to Fly.io

The bot runs as one always-on Fly Machine with its SQLite journal on a Fly volume. Nothing is exposed to the internet: the health check is private to Fly.

You need `flyctl`, logged in (`fly auth login`).

## 1. First deploy

```bash
# The app name is set in fly.toml (`app = "supermeme"`).
fly apps create supermeme

# The journal volume. Use the same region as primary_region in fly.toml.
fly volumes create tradingbot_data --region iad --size 1

# Your Claude API key, stored encrypted by Fly and never in git.
fly secrets set ANTHROPIC_API_KEY=sk-ant-...

fly deploy

# Exactly one machine: SQLite lives on one volume and must have one writer.
fly scale count 1
```

## 2. Check it's working

```bash
fly logs                                             # live logs
fly checks list                                      # health check status
fly ssh console -C "python -m tradingbot health"     # heartbeat ages
fly ssh console -C "python -m tradingbot report"     # the full report
```

Watch the first hour of logs after setting the API key. That's the first real Claude call, so look for `analysed ... cost=$` lines and no API errors.

## 3. Back up the journal

The bot backs itself up once a day, on the first scan after midnight UTC (`TB_BACKUP_HOUR_UTC`). It also makes one straight away on first start-up.

| Copy | Where | Kept for |
|---|---|---|
| Compressed journal (`tradingbot-YYYY-MM-DD.db.gz`) | `/data/backups` on the volume | Newest 7 (`TB_BACKUP_KEEP_LOCAL`) |
| The same file, uploaded | Your Tigris bucket under `journal/` | Forever (each is small) |
| Whole-volume snapshot | Fly, automatic | 14 days |

**Turn on the bucket upload (once):**

```bash
fly storage create        # creates a Tigris bucket and adds its credentials to the app
git pull && fly deploy
```

`fly storage create` prints the bucket credentials once, so save them in your password manager.

**Check backups:**

```bash
fly ssh console -C "python -m tradingbot backup-list"   # local and bucket copies
fly ssh console -C "python -m tradingbot backup-now"    # make one immediately
```

The `report` also ends with a `LAST BACKUP` line, and a failed backup is logged as `daily backup failed` without stopping trading.

**Get a copy onto your laptop**, either from the volume:

```bash
fly ssh sftp get /data/backups/tradingbot-2026-10-12.db.gz ./
gunzip tradingbot-2026-10-12.db.gz
TB_DB_PATH=./tradingbot-2026-10-12.db python -m tradingbot report
```

or from the bucket, using any S3 tool with the credentials `fly storage create` printed (endpoint `https://t3.storage.dev`, region `auto`).

**Snapshot retention:** if you created the volume by hand before the first deploy, set retention explicitly:

```bash
fly volumes list                                      # find the volume ID
fly volumes update <volume-id> --snapshot-retention 14
```

## 4. Change settings

Any setting can be changed with an env var, either in `[env]` in fly.toml (then `fly deploy`) or as a secret (it restarts the machine):

```bash
fly secrets set TB_MIN_LIQUIDITY_USD=30000 TB_MAX_ANALYSES_PER_HOUR=10
```

## 5. Optional: canary trades (real money)

Use a **new wallet** funded only with the canary budget in USDC, plus about 0.05 SOL for fees.

```bash
fly secrets set \
  TB_CANARY_EVERY_N=3 TB_CANARY_USD=5 TB_CANARY_BUDGET_USD=100 \
  TB_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK \
  TB_SOLANA_RPC_URL=https://your-rpc-provider/... \
  TB_KEYPAIR_JSON="$(cat canary-keypair.json)"
```

At start-up the entrypoint writes the key to `/run/secrets` with owner-only permissions and removes it from the bot's environment. It is never written to the volume, so it never appears in snapshots or backups. The public Solana RPC is rate-limited; a free Helius or QuickNode endpoint is more reliable.

## 6. The bot improves itself: what it changes and how to undo it

Learning runs on its own thread, capped at $10/day of Claude spend (`TB_LEARNING_BUDGET_USD_PER_DAY`). Every part works towards one goal, written in the protected `tradingbot/learning/mission.py`: the most long-run net profit after all costs, without risking the account.

| Layer | What changes | How to see it | How to undo it |
|---|---|---|---|
| Post-mortems | Nothing directly. Each closed trade, and each strong pump it passed on, is reviewed | `python -m tradingbot postmortems` | n/a |
| Playbook | Lessons the analyst reads (25% of analyses run without them as a control) | `python -m tradingbot playbook` | Retired automatically when contradicted |
| Settings | Stops, targets, filters, conviction threshold, within hard limits | `python -m tradingbot settings` | Automatic rollback, or `python -m tradingbot settings-rollback` |
| **Code** | **The bot's own source code (except protected files)** | `python -m tradingbot code-versions`, `code-diff vN` | **Automatic rollback, or `code-rollback vN` / `code-rollback image`** |

Run them on Fly with `fly ssh console -C "python -m tradingbot <command>"`.

**Give the bot ideas.** You can queue your own improvement for the engineer; it is built, tested and put on probation like any other change:

```bash
fly ssh console -C 'python -m tradingbot propose "Mention velocity factor" --idea "Count recent Reddit posts mentioning the token via the public search JSON and add it as a factor" --priority 1'
fly ssh console -C "python -m tradingbot proposals"   # queue and results
```

**Social score.** Each analysis records Claude's 0–1 score for organic social demand, plus mentions found, notable accounts and how recent the buzz is. The report's `SOCIAL SCORE vs OUTCOME` section shows whether high-scoring tokens actually do better. `TB_MIN_SOCIAL_SCORE` (default 0, no gate) is a buy threshold the optimiser can raise if the data supports it.

**Self-written code, step by step.** At most once a day, the engineer takes the highest-priority code proposal from the optimiser, edits a copy of the code with Claude, and ships it only if:
- no protected file changed: risk rules, config limits, journal, execution and wallet code, health, backups, CLI, the learning system, and every existing test;
- it compiles and imports, and doesn't touch keys or live-trading switches;
- the **full test suite passes**, including `tests/test_invariants.py` (unsafe tokens always rejected, stops always fire, sizes capped, honeypots blocked, live trading locked).

**Every version is kept, forever.** Each shipped version is stored as an immutable, read-only, checksummed copy in `/data/code/versions/vN`, with its parent, the proposal, a summary and the exact diff. It is also archived to your storage bucket as `code/vN.tar.gz`. Nothing is overwritten or deleted, so you can always go back:

```bash
fly ssh console -C "python -m tradingbot code-versions"        # list all versions, which is active
fly ssh console -C "python -m tradingbot code-diff v3"         # see exactly what v3 changed
fly ssh console -C "python -m tradingbot code-rollback v2"     # run v2 from the next start
fly ssh console -C "python -m tradingbot code-rollback image"  # back to the deployed code
fly apps restart supermeme                                     # apply
```

**Automatic rollback.** A new version is on probation:
- **crash loop:** the start-up script falls back to its parent after 3 failed boots;
- **failed checksums:** same fallback;
- **20 loop errors, or it stops analysing tokens:** the bot rolls it back;
- **worse trading:** after 10 trades, if Claude's edge over the `filters_only` baseline dropped by more than 5% per trade, it rolls back.

**Keeping self-written code across deploys.** A new `fly deploy` always runs the new image; versions built on the old image are set aside, though still listed and archived. To carry them forward, let the bot push each version to a GitHub branch, then merge that branch before deploying:

```bash
fly secrets set GITHUB_TOKEN=<fine-grained token: contents read/write on this repo> \
  GITHUB_REPO=Mezfinance/Tradingbot GITHUB_BASE_BRANCH=<your deploy branch> \
  GITHUB_BRANCH=bot/self-improvements
```

The bot only ever pushes to `GITHUB_BRANCH`, never to your base branch. To switch self-writing off: `fly secrets set TB_ENGINEER_ENABLED=false`.

## 7. Pump watcher: research data, and the keys it can use

The watcher records every new Solana pool (pump.fun launches sampled at 20%, every graduation)
and the factors around it, to find what predicts a pump. It never trades. Data lives in
`/data/watch.db`; a backup and a full analysis are uploaded to the bucket daily (`watch/`).

```
fly machine exec <machine-id> "python -m tradingbot watch-status" -a supermeme     # is it collecting?
fly machine exec <machine-id> "python -m tradingbot watch-links" -a supermeme      # 7-day download links
fly machine exec <machine-id> "python -m tradingbot watch-report-now" -a supermeme # write a report now
fly machine exec <machine-id> "python -m tradingbot watch-report" -a supermeme     # print the analysis
```

Optional keys switch on more factors. Without them those factors are skipped, nothing breaks:

```
fly secrets set HELIUS_API_KEY=... -a supermeme      # bundles, snipers, holders, wallet age/funder
fly secrets set X_BEARER_TOKEN=... -a supermeme      # posts with the contract address, author reach
fly secrets set TB_TG_CHANNELS="chan1,chan2" -a supermeme   # public Telegram calling channels (t.me names)
```

Budgets (spread evenly over each UTC day):

| Setting | Default | Notes |
|---|---|---|
| `TB_HELIUS_DAILY_CREDITS` | 30000 | ~0.9M credits/month, fits Helius free (1M). Developer plan (10M): try 300000 |
| `TB_X_DAILY_BUDGET_USD` | 3.0 | X pay-per-use, ~$0.005 per post read; ~$90/month at the default |
| `TB_NARRATIVE_DAILY_USD` | 2.0 | Haiku narrative tags, ~$0.0003 per token |
| `TB_ENRICH_MIN_BUYERS_M5` | 20 | launches need this many buyers at 5 minutes for Helius/X lookups |

Optional lists switch on five more factors (FACTORS.md #86, #108, #109, #115, #197):

```
fly secrets set TB_KOL_WALLETS="wallet1,wallet2" -a supermeme        # influencer / copy-traded wallets
fly secrets set TB_CEX_WALLETS="wallet1,wallet2" -a supermeme        # exchange hot wallets
fly secrets set TB_X_PAID_CALLERS="handle1,handle2" -a supermeme     # paid promoter X accounts
fly secrets set TB_X_WATCH_ACCOUNTS="elonmusk,cz_binance" -a supermeme  # mega-accounts to match themes against
```

`watch-status` shows how many tokens each source has enriched and today's spend per budget.

## If Claude calls fail

Billing or key problems (for example "credit balance is too low") pause Claude calls for 10 minutes and log `Claude API unavailable`. Rate limits and Anthropic outages pause them for 1 minute. In both cases candidates stay queued and are analysed once the API works again, with no restart needed. Fix billing at console.anthropic.com, or a bad key with `fly secrets set ANTHROPIC_API_KEY=...`.

## How it stays up

- The **monitor** loop writes a heartbeat every 10s and the **scan** loop after every cycle.
- An in-process **watchdog** exits the bot if the monitor is silent for 5 minutes or the scan loop for 30 minutes.
- Fly's `restart policy = "always"` starts it again. On start-up the bot logs how long it was down and how many positions were unmanaged; `report` shows the total.

## Cost

A `shared-cpu-1x` machine with 512 MB plus a 1 GB volume costs a few dollars a month. The Claude API will cost more; the report's `net after API $` line shows whether it pays for itself.

## Strategy 1 paper short book (separate Fly app)

`shortbook/` paper-shorts new exchange listings (see `research/listings/STRATEGIES.md`). It runs as its own Fly
app in Sydney (Binance futures and Bybit refuse US addresses). It never places orders and needs no keys.

```sh
fly apps create shortbook-paper                       # pick another name if taken, and change `app` in fly.shortbook.toml
fly volumes create shortbook_data -r syd -s 1 -a shortbook-paper
fly deploy -c fly.shortbook.toml
fly machine list -a shortbook-paper                    # note the machine ID
fly machine exec <machine-id> "python -m shortbook check" -a shortbook-paper   # every venue should say ok
```

`fly ssh console` can hang at "connecting" (WireGuard tunnel probe); `fly machine exec` doesn't need the tunnel
(`fly wireguard websockets enable` usually fixes ssh). If a perp venue says FAILED from Sydney, move the app: set `primary_region` (e.g. `sin`, `nrt`, `hkg`) in
`fly.shortbook.toml`, create the volume in that region, deploy again and re-run `check`.

Day to day:

```sh
fly machine exec <machine-id> "python -m shortbook status" -a shortbook-paper   # heartbeat, NAV, open shorts, pending listings
fly machine exec <machine-id> "python -m shortbook report" -a shortbook-paper   # results by group vs the research, skip reasons
fly logs -a shortbook-paper                                           # new markets, SHORT / COVER lines
```

The first pass records every existing market as a baseline; only markets that appear after that are traded.
Settings are `SB_*` env vars (`shortbook/config.py`), e.g. `SB_CASH_USD`, `SB_GROUPS`, `SB_TRADE_PCT`, `SB_OI_CAP_PCT`.

### R3 paper book (12-07, second paper book, never live)

`SB_EXTRA_BOOKS = "r3"` plus `SB_R3_*` in `fly.shortbook.toml` start a second paper book beside the main one
(`shortbook/multi.py`; db `/data/shortbook_r3.db`, port 8081, SB_LIVE forced 0). Read it with
`python -m shortbook --book r3 status|report|leverage|check`. Deploy steps: `/mnt/project-files/shortbook-expand/r3_deploy.txt`.
A deploy restarts the machine; the detached carry paper book must be restarted after it.

### Live mirror (REAL MONEY, `shortbook/live.py`)

The paper book keeps deciding; `SB_LIVE=1` copies each new paper short to Bybit (Gate if Bybit has no perp) at
10% of live NAV (max `SB_LIVE_MAX_TRADE_USD`=150), 1x isolated, and covers it when the paper short closes (7 days).
Without `SB_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK` it is a DRY run: rows with status `dry`, no keys, no orders.
`M` below is the shortbook machine ID (`fly machine list -a shortbook-paper`). Background every exec that does work.

1. Dry run (no money): `fly secrets set SB_LIVE=1 -a shortbook-paper` (restarts the machine; the paper book resumes
   from its DB). Logs show `LIVE MIRROR ON (DRY)`; `python -m shortbook live-status` lists dry copies.
2. Keys: on a dedicated Bybit subaccount (Unified Trading) and a Gate subaccount, create API keys with derivatives
   orders + positions only, withdrawals and transfers OFF, IP allow-list if the app has a static egress IP. Then
   `fly secrets set BYBIT_API_KEY=... BYBIT_API_SECRET=... GATE_API_KEY=... GATE_API_SECRET=... -a shortbook-paper`.
3. Fund the subaccounts (e.g. 700 USDT Bybit, 300 USDT Gate futures), then
   `fly machine exec M "python -m shortbook live-check" -a shortbook-paper`: equity on both, Bybit margin mode.
4. If Bybit says `REGULAR_MARGIN`: `fly machine exec M "python -m shortbook live-setup" -a shortbook-paper`
   (sets the subaccount to ISOLATED_MARGIN; no orders). Re-run `live-check`.
5. Arm (only after the go-ahead): `fly secrets set SB_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK -a shortbook-paper`.
   Only paper shorts opened after this restart are copied.

Kill switch: `fly machine exec M "sh -lc 'python -m shortbook live-stop > /tmp/stop 2>&1 & echo started'" -a shortbook-paper`
then `fly machine exec M "cat /tmp/stop" -a shortbook-paper` (no new shorts, every live short covered reduce-only).
Fallbacks: close the positions in the Bybit / Gate app; `fly secrets unset SB_LIVE_CONFIRM -a shortbook-paper`
(back to dry); delete the API keys. `live-resume` clears the halt (shorts opened while halted are never copied).
No new shorts while live NAV < `SB_LIVE_MIN_NAV_USD`=750.

### Moving the live book to a Bybit Copy Trading master account (12-13)

The whole live book moves: the Bybit key becomes the Copy Trading Classic Master Trader sub-account's key; same
`live_positions` table, same track record (Gate stays the fallback). Followers only copy symbols whose
instruments-info `copyTrading` is `both`/`utaOnly`; with `SB_LIVE_COPY_CHECK=1` the mirror reads it before each Bybit
entry and `SB_LIVE_NONCOPY` decides a non-copyable one: `gate` (default: next venue, skipped if no Gate perp),
`bybit` (trade it anyway, followers miss it), `skip`. `SB_LIVE_MAX_TRADE_USD=0` = no dollar cap (10% of NAV).
Orders retry once with positionIdx 2 if the master account is in hedge mode (Bybit 10001).

1. Deploy the code (behaviour unchanged until the secrets below are set): `fly deploy -c fly.shortbook.toml`.
2. Apply as Master Trader, create the Master Trader sub-account, move the book's USDT there, create its API key
   (Contract Orders & Positions, no withdrawals, IP-locked to the app's static egress IP).
3. Easiest: switch after every open Bybit live short has covered. Otherwise run
   `python -m shortbook live-rehome` first and set `BYBIT_OLD_API_KEY/SECRET` (the old account's key): those
   shorts are covered later with the old key and its equity stays in NAV until then.
4. Switch, dry: `fly secrets unset SB_LIVE_CONFIRM --stage -a shortbook-paper`, then
   `fly secrets set BYBIT_API_KEY=... BYBIT_API_SECRET=... SB_LIVE_COPY_CHECK=1 SB_LIVE_NONCOPY=gate SB_LIVE_MAX_TRADE_USD=0 -a shortbook-paper`.
5. `live-setup` (ISOLATED_MARGIN on the master account) and `live-check` (equity, margin mode, `bybit_btc_copytrading`).
6. Re-arm (Jerome only): `fly secrets set SB_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK -a shortbook-paper`.

### Vault mode (REAL MONEY, `shortbook/vault.py`; MZF strategy vault on Base)

The live mirror trades for `MZFStrategyVault` (mzf-protocol ADR 0014/0015) instead of the $1k account: every
`SB_VAULT_REPORT_S`=300 s it marks the Bybit account conservatively (unified equity + funding wallet minus the cost
of closing every short now: ask above mark, 0.055% taker, sqrt impact), books vault sends Bybit has credited
(by deposit tx hash), withdraws free USDC to the vault when queued exits need it (never margin of open shorts),
posts `reportNav`, runs `settle`, sends free idle USDC to Bybit, and sweeps landed USDC from the funding wallet into
trading. The mirror then sizes each short at 10% of vault NAV net of queued exits, Bybit only, no $150 cap, at most
`SB_LIVE_OI_CAP_PCT`=2% of Bybit open interest; it opens nothing when the last vault pass is older than 2 x 300 s
or NAV < 750 (no halt). One live mirror per app: vault mode replaces the $1k sizing, so its keys point at the
vault's own Bybit subaccount. Without `SB_VAULT_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK` it is DRY (reads, logs, journals
what it would do; no transaction, no withdrawal). The image needs `eth-account` (Dockerfile.shortbook installs it).

1. Deploy the vault on Base (mzf-protocol `script/DeployStrategyVault.s.sol`, venue = the subaccount's USDC deposit
   address on Base), grant `NAV_REPORTER` and `STRATEGY_OPERATOR` to two fresh hot keys, governance multisig keeps
   admin.
2. Bybit: a dedicated Unified subaccount in ISOLATED_MARGIN. Trading key as for the live mirror (withdrawals OFF).
   A second key with transfer + withdrawal only, IP allow-listed, withdrawal whitelist = the vault address only.
3. `fly secrets set SB_VAULT=1 SB_VAULT_ADDRESS=0x... SB_VAULT_DEPOSIT_ADDRESS=0x... VAULT_REPORTER_KEY=... VAULT_OPERATOR_KEY=... BYBIT_WD_API_KEY=... BYBIT_WD_API_SECRET=... -a shortbook-paper`
   (plus `BYBIT_API_KEY/SECRET` of the vault subaccount). Logs show `VAULT MODE ON (DRY)`.
4. Check: `fly machine exec M "python -m shortbook vault-check" -a shortbook-paper` = vault state, Bybit mark,
   key addresses, transferable USDC (reads only). `vault-status` = the last pass and the cash-move journal.
5. First real run with a small deposit (e.g. $500), arm only after the go-ahead:
   `fly secrets set SB_VAULT_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK SB_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK -a shortbook-paper`.
   Verify on that run: the send to Bybit is credited with its tx hash and marked `landed`; a test redeem pulls USDC
   on chain BASE and `settle` pays it; the reported NAV matches the account within the close cost.

Kill switch: `live-stop` as above (covers every short); `fly secrets unset SB_VAULT_CONFIRM` stops reports and cash
moves (the vault then refuses deposits and settles after 15 min of stale NAV); governance can pause the vault.


## Real-money launch canary (canary_rw50_sz)

Buys launchrw50_sz's thin-pool picks (rug-vs-win picks with under $15k liquidity at second 4, the band the sized
book trades at $250 and makes its money in) for real at $10 a trade ($50 book budget, $50 daily loss stop, at most
5 open) and sells them at pool minute 6, so its fills can be compared with launchrw50_sz's simulated trade on the
same token. Pools at $15k and above are skipped (`TB_LAUNCH_CANARY_MAX_LIQ_USD`, 0 = trade them all). The gap to the
twin is the simulator's error plus the size difference: the twin paid impact on $250, the canary on $10, so a canary
doing worse than its twin is a real warning. The sized book saw ~10 thin-pool picks an hour on 11-06; each real round
trip costs ~0.001 SOL, so buying all of them burns ~0.25 SOL a day. `TB_LAUNCH_CANARY_EVERY_N=4` buys 1 in 4 (~60
trades and ~0.06 SOL a day). Buys stop by themselves when the wallet holds under 0.01 SOL.

1. Make a **new wallet used for nothing else** (e.g. `solana-keygen new -o canary.json`; never commit it).
   Fund it with about $50 USDC and ~0.05 SOL (fees and token-account rent; rent comes back after each sale).
2. Set the secrets (the entrypoint writes the key to /run/secrets, never to the volume). The key can be either the
   solana-keygen JSON array or the base58 private key a wallet app exports (Phantom: Settings > Manage accounts >
   Show private key). Use `fly secrets import` so it never lands in your shell history:
   `fly secrets import -a supermeme`, then type `TB_KEYPAIR_JSON=<key>` and `TB_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK`
   on two lines and press Ctrl-D.
   Helius keys (11-10): `HELIUS_API_KEY` is the paid live account, used only by live execution (this canary) and
   the second-4 scorer; `BACKUP_HELIUS_API_KEY` is the research account (enricher, creator/operator reads,
   studies, paper-book helpers), which never touch the main key. If the main key refuses a call, live execution
   retries once on the public RPC (never the backup) and the scorer falls back to the backup.
3. Smoke test, one tiny real round trip on BONK:
   `fly machine exec <id> "python -m tradingbot canary-smoke --usd 2" -a supermeme`
   Check `buy` and `sell` both say `ok`, the round trip is a few % at most, and the wallet's USDC matches.
4. Switch it on: uncomment `TB_LAUNCH_CANARY = "1"` in fly.toml, `fly deploy`.
5. Watch: `python -m tradingbot canary-status [--hours N]` (limits, skips, failed txs, and real vs simulated per
   token). Kill switch: `canary-stop` (no new buys; open trades still sell at minute 6), `canary-start` to resume.
