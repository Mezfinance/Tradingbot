# CLAUDE.md

Context for new Claude Code sessions in this repo. **Read this first. Every time you push, update the "Current state" section here and add a full dated entry at the top of `HISTORY.md`.**

Three files hold the context; keep each in its role:
- **CLAUDE.md** (this file): what the repo is, a one-line module index, the conventions, and the current state. Keep it under ~50k characters; it loads into every session.
- **LAYOUT.md**: the full per-module reference (constants, defaults, CLI flags, design notes). Read the matching row before changing a module; when you change a module, update its row there and its one-liner here.
- **HISTORY.md**: every dated status entry (findings, results, decisions, live runs), newest first. Search it (`grep -n` a module, book or date) when you need the background to a piece of work.

## What this repo is

A Python 3.10+ Claude-driven Solana memecoin scanner/trader. Paper trading is the default. It was built as a better version of the "Grok bots" people promote online. `RESEARCH.md` holds the findings: the viral returns are survivorship bias, and the realistic edge comes from risk control plus measurement.

**Naming (user, 11-05):** every quant (systematic trading) strategy belongs to **MZFq**: Supermeme (this bot's books) and MZF Short Only (`shortbook/`) are MZFq programs. Lending strategies (on-chain venture debt, the `mzf-protocol` repo) are **MZF Protocol**. Use these names in docs, reports and the dashboard.

Other docs: `DEPLOY.md` (Fly steps, canary arming), `FACTORS.md` (300 candidate pump factors), `SHRED_DECODER.md` (shred / router decoder design), `HYBRID_CAPTURE.md` (two-feed capture schema), `research/listings/STRATEGIES.md` (short-only fund strategies).

## Layout (one line each; full detail in LAYOUT.md)

**Core trading**
| Path | Role |
|---|---|
| `tradingbot/config.py` | `Config` dataclass; every field overridable by `TB_<FIELD>` or `with_overrides`. Live mode needs `TB_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK` |
| `tradingbot/models.py` | `PairSnapshot`, `SafetyReport`, `FactorResult`, `Verdict`, `Position` |
| `tradingbot/factors.py` | Market filters -> safety filters -> weighted 0..1 score (no LLM); fresh vs established profiles, partial-lock exception |
| `tradingbot/analyst.py`, `triage.py`, `llm.py` | Claude analyst (Opus, web search, JSON schema) with a Haiku triage first pass; shared call helpers. Off in production (`claude_trading`=0) |
| `tradingbot/risk.py` | Deterministic sizing + `plan_exits` (stop, time stop, trailing, TP ladder) |
| `tradingbot/engine.py` | Monitor thread (prices, exits, canary timers, 1 s poll) + scan thread; books, model-signal buys, canary probe/entry pipeline, kill switch / abort / manual entry state |
| `tradingbot/journal.py` | Thread-safe SQLite journal (decisions, positions, fills, events, costs, equity, state); `MIGRATIONS` |
| `tradingbot/model_book.py` | Every paper book (model5, early, launch, rug-vs-win, band, hold, thin, sz, canary): routing (`signal_kind`/`wants`), sizes (`band_usd`), exits (`exit_deadline`, hold checks), `active_books` |
| `tradingbot/shadows.py`, `tracker.py`, `replay.py` | Baseline books, 24 h candidate price tracking, replay of exit rules over recorded paths |
| `tradingbot/report.py`, `costs.py` | `report` (model books, one row each; `--all` = old full report); API cost per call |
| `tradingbot/health.py`, `dashboard.py`, `dashpasskey.py` | `/health`, open address-only `/api/wallets` + `/api/addressbook`; live dashboard at supermeme.fly.dev (token or passkey sign-in; tabs MZFq / Supermeme / Market / Pools / Wallets / Canary settings / Shorts) |
| `tradingbot/backups.py`, `keyvault.py`, `provision.py` | Daily journal backup to the bucket; key vault + key-free address book; wallet rotation/top-up/provision CLI |
| `tradingbot/canary_settings.py` | Dashboard-editable canary settings, presets, coherence rules, overlay at `/data/canary_settings.json`, trade-journey view |
| `tradingbot/cli.py` | Every `python -m tradingbot <command>`; new commands must pass `python -m tradingbot run --help` and be tested through `cli.main` |

**Data clients** (all fail soft)
| Path | Role |
|---|---|
| `tradingbot/data/dexscreener.py`, `geckoterminal.py`, `rugcheck.py`, `jupiter.py` | Discovery + pair data; GeckoTerminal priority gate; Jupiter quotes/prices (paid key, shared requests) |
| `tradingbot/data/helius.py` | Helius RPC/history; roles LIVE (main paid key) vs RESEARCH (backup key); out-of-credits switch, adaptive pace |
| `tradingbot/data/pumpswap.py` | Pumpswap pool / LP-mint byte parsing, `arm_ok` |
| `tradingbot/data/pumpfun.py`, `xapi.py`, `telegram.py`, `extras.py` | Enrichment sources (pump.fun, X, Telegram, Jupiter/RugCheck/macro/free sources) |

**Execution** (real money where noted)
| Path | Role |
|---|---|
| `tradingbot/execution/sim.py` | Default paper executor (quote -> latency -> re-quote -> revert; own impact probe) |
| `tradingbot/execution/jupiter.py` | Live Jupiter executor (fills read from the confirmed tx, rebroadcast, sweep) — REAL MONEY |
| `tradingbot/execution/pumpswap_direct.py` | Direct pumpswap swaps, round-trip sim, feint, 1-slot probe, clip buys — REAL MONEY |
| `tradingbot/execution/lp_pumpswap.py` | LP-deposit entry / withdraw exit for the canary — REAL MONEY |
| `tradingbot/execution/rotating.py` | Canary wallet rotation (up to 10 wallets, LRU, falls through drained wallets) |
| `tradingbot/execution/paper.py`, `base.py` | Test-only flat-cost executor; `Fill` |
| `tradingbot/launch_canary.py` | Real-money launch canary book + confirmation-range gate, calibration, smoke tests |

**Watcher / launch scorer (research data, live signals)**
| Path | Role |
|---|---|
| `tradingbot/watcher.py`, `enrich.py` | Pump watcher (`watch.db`): GeckoTerminal snapshots, token info, candles, daily report; enrichment thread (lists, Helius, X, operator, creators, launch data) |
| `tradingbot/watch_analysis.py`, `watch_features.py`, `watch_features_more.py` | Dataset builder, rug-aware labels, factor features, daily report |
| `tradingbot/launch_live.py` | Second-4 launch scorer (LP-mint websocket), rug-vs-win / band / big models, signals, `launch-status` |
| `tradingbot/launch_hist.py`, `launch_analysis.py` | Chain-only history backfill of hand-made pools (`hist.db`), launch backtests |
| `tradingbot/market_monitor.py`, `flag_tracker.py`, `pool_bands.py` | Hourly market metrics, flags, per-band rug-vs-win tables (dashboard Market tab) |
| `tradingbot/pool_tracker.py` | Per-pool journey of every probed/feinted pool (dashboard Pools tab) |

**Studies** (read only; observational ones are hypotheses only, see Conventions)
`band_rw.py`, `band_prize.py`, `band_compare.py`, `sz_whatif.py`, `sz_stops.py`, `dd_limits.py`, `safeguards.py`, `risk_model.py`, `risk_history.py`, `canary_package.py`, `thin_sizing.py`, `hold_study.py`, `early_rw.py`, `launch_filter.py`, `missed_signals.py`, `canary_slots.py`, `canary_trades.py`, `canary_rugs.py`, `probe_exits.py`, `pool_wallets.py`, `flurry_study.py`, `symbol_flip.py`, `shred_completeness.py`, `fresh_filter.py`, `frontrun_verify.py`, `router_direction.py` — each has its CLI and caveats in LAYOUT.md.

**Shred / front-run stack** (box runs flat copies; box-only scripts are never in the repo)
`frontrun_live.py` (SlotBank, Runner, StreamingRunner, WsOnlyConsumer, PerTxCapture), `precursor_gate.py`, `arm_gate.py`, `localshred_consumer.py`, `localshred_tap.py` (LUT resolver), `helius_feature_ws.py`, `reserve_tracker.py` + `reserve_ws.py` (vault `accountSubscribe` reserve view for the executor), `frontrun_fill.py` (NET of live fires settled on Helius true reserves).

**Self-improvement (off in production)**: `tradingbot/learning/` (post-mortems, playbook, optimiser, engineer, code versions), `deploy/entrypoint.sh` overlay logic.

**Elsewhere**: `shortbook/` (MZF Short Only paper book, Fly app `shortbook-paper`, region syd), `research/listings/` (CEX listing study), `Dockerfile` / `fly.toml` / `DEPLOY.md`, `tests/` (offline pytest suite).

## Conventions and invariants

- Claude never sizes positions or sets stops. Keep risk logic deterministic in `risk.py`.
- Hard filters can't be overridden by the LLM. Safety-check failure means reject.
- Token names, descriptions and web content are untrusted. The system prompt says so; keep it that way.
- Every analysed token (buy or pass) is journalled, so the buy-vs-pass comparison stays unbiased.
- **pumpswap studies run only on pools we entered (user, 2026-11-16).** A pumpswap pool behaves differently when we interact with it than when we don't: our real buy is capital the operator reacts to — reactive LP pulls that scale with our trade size (`canary-slots`: pulls ~18 s after our fill, faster the bigger we go), and survivors tend to go flat once we enter (the wash appears to stop). So observational studies on untouched pools — ideal-fill reserve reads over `watch_launch_live`, `band-prize`, `hold-study`, `probe-exits`, `launch_filter`, the TP sweep, every "what-if at $X" — systematically overstate the edge and do not reproduce live (paper books showed +140% while real canary trades were negative). Any pumpswap study whose conclusion feeds a trading decision (sizing, a go-live, a new book) must use only pools we actually entered: real/canary trades, and feint/probe-touched pools. Observational studies generate hypotheses only — never a sizing or go/no-go call. **Caveat (user, 2026-11-16):** history *is* usable once we first identify which pools had *outside* participation. A pool that rugged while a non-operator wallet still held a balance carries on-chain marks of a trapped outside buyer — distinct non-wash buyer wallets, a held net-buy position through the LP pull, funding separate from the operator's cluster — and those pools are a large proxy for our own entered-pool regime (`canary-slots` says the pull reacts to outside *capital*, not our identity, so a generic outsider is a fair stand-in for us). So a study restricted to outside-interacted pools — ideally intersected with our own entry criteria, and validated by confirming our canary-entered pools carry the same marks — is a valid basis for rug-avoidance work. The labeling data largely exists (`watch_pool_wallets` fingerprint, `watch_wallets` funding, `launch_hist`/`helius.trades` streams). Pure-wash pools nobody outside touched stay excluded.
- Solana USDC mint: `EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v`.
- `tests/test_invariants.py` encodes the safety guarantees self-written code must keep; never weaken it, and keep `engineer.PROTECTED` covering risk, config, journal, execution, learning and CLI.
- Run `python -m pytest -q` before pushing. Run `python -m tradingbot scan` for a live, cost-free smoke test.
- **Always run `fly machine exec` commands in the background** (user, 11-11). `fly machine exec` cuts long output and times out on slow commands, so a foreground run can report failure while the work actually ran (as a canary top-up did on 11-11). Background every command that does real work — sweeps, transfers, re-provisions, backfills, studies, `canary-stop`/`-start`, any scripted on-chain or SQL job — with `"sh -lc '<cmd> > /tmp/out 2>&1 & echo started'"` (or `nohup ... &`), then read the result with a separate `fly machine exec <id> "cat /tmp/out"`. Only a trivial, instant read (a single `cat`, one small query) may run in the foreground. When handing the user a command to paste, hand the backgrounded form plus its `cat` step.
- **Always deliver an edit as a runnable command, never as a manual "change these lines" instruction** (user, 11-25). Whenever the user has to apply a change themselves — a box-only file not in the repo (`run_ws.py`, `probe.py`, `frontrun_live.py` and the other flat modules on the Hetzner box), anything on a remote machine, or any file this session cannot Edit directly — hand them a single idempotent command that applies it: an anchored exact string-replace or append (a `python - <<'PY'` / `cat >> … <<'END'` heredoc) that backs up the original, aborts without writing if an anchor is missing or matches more than once (so a file is never half-edited), and byte-compiles the result. Validate it locally first against a simulated copy of the target file. Do NOT give a list of snippets to paste by hand (a misplaced hook wastes a run) and do NOT re-type file bodies into chat — extract the exact source with `awk`/`sed` and embed it. The box is not a git checkout (`/root/ls` has no `.git`), so a box module that gained repo code today must be patched in place by command, not `git pull`.
- **Watching a backgrounded log: never chain `tail -f` into another `tail`/line-counting filter** (user, 11-20). Python output buffering is already handled by running the script with `python -u` (the box's `absfast.py`/`absmove.py`/shred scripts), so a log watch that shows nothing is almost always a *pipe* bug, not a Python buffer: `tail -f LOG | tail -n 1` (and any `tail -f | <filter that waits for EOF>`) blocks forever, because the downstream filter only emits at end-of-stream and a `-f` stream never sends EOF. To watch live, use a single `tail -f "$(ls -t ~/absfast-*.log | head -1)"` with no second pipe; to filter a live stream, pipe to `grep --line-buffered -E '...'` (the `--line-buffered` is what makes lines appear immediately) and do not append a trailing `| tail`. For a point-in-time read use plain `tail -n N LOG` (no `-f`), which returns at once.
- **Live fire needs `CONFIRM=1`, and set the priority fee with `PRIORITY_MICRO` (box, user, 11-20).** `MODE=fire` alone does NOT place live trades — the fire path is gated on `CONFIRM=1` as well, so a fire command without it is a no-op (easy to drop by accident). The priority fee is set via `PRIORITY_MICRO` (micro-lamports per compute unit; e.g. `PRIORITY_MICRO=1000000` ≈ 1 lamport/CU × CU_LIMIT ≈ ~$0.017/tx, so across buy+sell+residual ≈ ~1% of a $5 trade — a FIXED per-tx cost that dilutes at larger size, the main knob on the net-to-gross floor besides size). A full live `absfast_tight.py` fire command: `set -a; . ~/.shredenv; set +a` then `MODE=fire CONFIRM=1 SIDE=up CUT=0.30 MIN_LIQ_SOL=20 SOL_USD=83 FRONT_USD=5 SLIP_BPS=500 PRIORITY_MICRO=1000000 BUY_RETRIES=2 BUY_RETRY_S=0.3 GAP_DELAY_S=0.8 MAX_ATTEMPTS=12 TIMECAP=0 ~/sv/bin/python -u ~/absfast_tight.py`. (`WS_ENDPOINT` for the live-reserve stream is read from `~/.shredenv`; a missing/failed WS prints `ws_reserves off: ...` and falls back to poll reserves.)
- **Infrastructure access + the LocalShred capture→merge→study runbook (user, 11-22; stop dropping this).** **Nuremberg shred box (Hetzner):** `ssh -i ~/.ssh/hetzner_box root@46.224.24.23`; the box runs `run_localshred.py` (LocalShred proxy → entry stream → `localshred_consumer` decode), writing its `--capture` feature JSONL (per-slot buy/sell/buyers of each fresh pool) to `/root/ls/ourfeed.jsonl` (append-only; `ls -la ~/ls/*.jsonl` if the path moved). **Fly:** app `supermeme`, machine `863746ae7e73e8`, files under `/data`; studies run via backgrounded `fly machine exec` (see the rule above). **Capture → Fly transfer** (gzip first — a raw ~60 MB `fly ssh sftp put` hangs): on the box `cp /root/ls/ourfeed.jsonl /root/ls/snap.jsonl && gzip -f /root/ls/snap.jsonl`; on the Mac `scp -i ~/.ssh/hetzner_box root@46.224.24.23:/root/ls/snap.jsonl.gz ./snap.jsonl.gz`, then `fly ssh sftp shell -a supermeme` → `put ./snap.jsonl.gz /data/ourfeed.jsonl.gz`; on Fly `gunzip -f /data/ourfeed.jsonl.gz`. **Merge** (our features + the Helius price path, research key; dedups pools and drops pump graduations): `python -m tradingbot localshred-merge --capture /data/ourfeed.jsonl --out /data/ourflows.jsonl --max-credits N --rps 2` (~60 credits per unique hand-made pool; a 12 h capture ≈ 1–2k pools). **Study + export the train=serve gate:** `python -m tradingbot flurry-study --flows /data/ourflows.jsonl --frontrun --gate-vis full --export-gate /data/gate_ours.json`. Deploy from the Mac with `git pull && fly deploy` (always kills running processes). The repo decode/merge/study code is `tradingbot/localshred_consumer.py`, `localshred_tap.py`, `flurry_study.py` (`merge_capture_flows`, `_frontrun`), `data/helius.py` (`history_window`); the box's `run_localshred.py` + LocalShred `API_KEY` are box-only, never in the repo. **Hybrid live-measurement mode (box, 11-23):** `run_hybrid.py` (box-only, never in the repo; drives the repo flat modules `frontrun_live.py` (`HybridConsumer`/`HybridRunner`), `helius_feature_ws.py`, `localshred_consumer.py`, `localshred_tap.py`, `precursor_gate.py`) runs the train=serve gate live: **shreds score the current slot** (`on_shred_slot`, fire trigger — the gate is price/magnitude-free so missing reserves don't matter), **Helius `transactionSubscribe` rebases the history** (per fresh pool, vault-delta classified incl. aggregator CPIs → `FullSlotAggregator` → `on_helius_slot`), combined exactly as `flurry_study._hybrid_bank` (pinned by `tests/test_hybrid_live.py` + `tests/test_helius_feature_ws.py`). Fires `gate_hybrid.json` → `/root/ls/hybrid-fires.jsonl`, **no money**. **The Helius research WS key is in the box env (`~/.shredenv`)** — `run_hybrid.py` reads it from env (`WS_ENDPOINT` / `HELIUS_WS_URL` full url, else builds from `HELIUS_API_KEY`); never pass the key on the command line (it leaks into `ps`/logs) and never the live key. **Two feed gotchas fixed 11-23 (the first hybrid run fired 2080/hr on one washbot with ZERO `N`-motifs because the rebase was dead):** (1) `transactionSubscribe` MUST send `maxSupportedTransactionVersion >= 1` — with 0 Helius rejects every (v1) pumpswap tx and returns an error stub (slot/signature/error, no body), so the full bank never gets a payer or vault delta; (2) the real notification nests the tx one level deeper than the flat shape — `params.result = {slot, signature, transaction: {transaction:{signatures, message:{accountKeys}}, meta, version}}` — so `helius_feature_ws.normalize_notification(result)` unwraps it to the flat `{slot, transaction:{message}, meta}` `swap_from_tx` expects (accountKeys are jsonParsed `{pubkey,...}` dicts). **No per-pool fire dedup** (owner, 11-23): the gate fires on EVERY qualifying slot (a setup seen twice fires twice); the live rate is read raw against the study's ~1000 fires / 12 h on ~200 winners (top-1% logit), NOT restricted. Start: `cd /root/ls && set -a; . ~/.shredenv; set +a; nohup ~/sv/bin/python -u run_hybrid.py --gate gate_hybrid.json --out hybrid-fires.jsonl > hybrid.log 2>&1 &` (`--addr host:port` if the proxy's `--grpc-service-port` isn't `127.0.0.1:9898`). Watch with a single `tail -f /root/ls/hybrid.log` (no second pipe, per the rule above).

## Current state (2026-11-29)

Summary only; details and numbers in HISTORY.md (newest first).

- **Live on Fly (app `supermeme`, machine `863746ae7e73e8`, performance-2x / 4 GB, files under `/data`)**: watcher + enricher, the second-4 launch scorer, the market monitor, the dashboard, and the paper launch books (sz = `launchrw50_sz` is the reference book; the full on/off list is `TB_DISABLED_BOOKS` and the `TB_LAUNCH_*_BOOK` flags in `fly.toml`). Claude trading is off. The real-money canary is controlled from the dashboard Canary settings tab (overlay file wins over env); check its state there or with `canary-status` before assuming it is on or off.
- **Helius keys**: main (`HELIUS_API_KEY`) = paid live key, used only by live execution and the scorer; backup (`BACKUP_HELIUS_API_KEY`) = research key for studies and paper books; `HELIUS_BACKFILL_API_KEY` = history backfill only.
- **Shortbook** (`shortbook-paper`, syd): Strategy 1 listing shorts on paper, with 1x-4x leverage profiles; the one validated edge so far.
- **Earlier shred work (gate_1790, superseded):** Gate `gate_1790.json` (peek5 WS-only fit, top 0.25%, landing N+1) runs live as `run_localshred.py --gate gate_1790.json --arm --tier ... --hold 2` (MEASURE): ShredStream discovery -> Helius sec-4 `arm_ok` read -> shred scoring -> fires, ~5/hr at tier 1. LUT resolution fixed the symbol-flip. The remaining gap is recall: 43-63% of fresh-pool swaps arrive through aggregator CPIs that a top-level decode can't see.
- **S.. gate retired (11-29).** Live runs from `/root/ls/prev2` got fast (early fire, sig->buy 1, blind hold 2) but `firestudy.py` showed the ideal 1-3 slot move after a fire is about 0%, and every big move was an LP pull or reserve collapse. The S.. fit had used `--keep-artifacts`. Box patches for that runner live in `/mnt/project-files/box-patches/` (see HISTORY 11-28/11-29).
- **Current work (11-29):** a shred-only capture from `/root/ls` (LUT, v2 decode, router rules feeding the capture, no `--fire`), then merge on Fly and an edge study on the full feed with the **pull guard on**: artifact drop on (never `--keep-artifacts`), a pull in the hold window = -100%, plus a SOL-reserve floor / collapse guard (to be added to `flurry_study`).
- **Next steps**: (1) capture ~6 h; (2) gzip -> Fly -> `localshred-merge` (research key, ~60 credits/pool); (3) `flurry-study --frontrun --gate-vis full` with the pull guard; (4) only an edge that survives the guard goes live.
- **Settled, don't redo**: observational studies on untouched pools overstate the edge (see Conventions); up-move mid-to-mid scalps invert on real fills (buy the spike top, sell the reversion); stop losses don't save one-transaction LP pulls; the per-tx capture path was dropped as unreliable (11-25); pump.fun short holds have no edge.

## Realism roadmap / ideas

Moved to the end of HISTORY.md.
