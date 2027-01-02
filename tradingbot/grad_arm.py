"""Graduation crank, TRIGGERS + ARMED mode (12-17, Jerome: race the crank AND complete curves ourselves, "we can do
both"). REAL MONEY only with --fire AND env CONFIRM=1. Without both (the default) it is a DRY RUN: on every trigger it
builds and signs the real transactions (real wallet, real durable nonce, real lookup table), SIMULATES one of them on
chain (simulateTransaction, sigVerify off, nothing sent) and HOLD_S later reads what the pool did, so the log shows
whether each trade would have worked and roughly what it would have made.

Own process with its own Helius websocket (same curve subscription as grad_curve.py: BondingCurve accounts with
< ~1.8 SOL left, pushed at `processed`). No runner restart, the shred proxy is untouched. Two triggers per curve,
each at most once:
  * complete  curve NOT complete and the SOL to buy the rest (fee incl.) <= GRAD_COMPLETE_MAX_SOL:
              ONE tx = completing curve buy (amount = remaining real_token, partial_fill, max_sol_cost = estimate +
              GRAD_COMPLETE_SLIP_BPS) + MigrateV2 + our pool buy of GRAD_SOL. Atomic: if anyone completes the curve
              first, our curve buy fails and the whole tx fails (fees only).
  * race      curve complete and its real SOL still in it (not migrated yet): ONE tx = MigrateV2 + our pool buy.
              If someone migrated first, MigrateV2 is a no-op success and our buy runs behind the winner's big buy;
              min_out (expected tokens at the seed price - GRAD_SLIP_BPS) is what makes that tx fail instead.
Every route signs the same instruction list on the same durable nonce (so at most one version lands, only its tip
is paid): jito (bundle of the one tx, Jito tip inside), sender (Helius Sender tip inside), staked (no tip).

Armed: one trade at a time, GRAD_MAX_TRADES, GRAD_MAX_LOSS_SOL (wallet vs start), wallet must cover the trade +
GRAD_RESERVE_SOL, halt file grad.halt beside this file. After landing: crank won? (our tx's logs: MigrateV2 did the
migration vs 'already migrated'), sell the whole balance GRAD_HOLD_S (300) later, then the pool's first txs (who
migrated, did a big buy follow) and true net from the wallet balance.

Rows (grad-arm.jsonl): kind 'garm' per trigger (timings, sizes per route, expected tokens / min_out, sim result:
err, units, SOL spent, tokens out, crank no-op), kind 'garm_after' HOLD_S later (pool reserves, would-be sell value,
dry net, the pool's first txs with SOL in), kind 'garm_trade' per armed trade.

    python grad_arm.py run [--fire] [--out grad-arm.jsonl]      dry unless --fire AND CONFIRM=1
    python grad_arm.py summary [grad-arm.jsonl]
    python grad_arm.py slotpos [grad-arm.jsonl] [--n 5]          where in the slot the winning migration landed
Shred trigger (12-17, GRAD_SHRED_PORT 47311, 0 = off): the dip runner (--grad 1) forwards top-level pump curve
buys + migrations over UDP; a buy covering a watched curve's remaining tokens fires the race bundle straight away
(row trigger 'shred', shred_slot / shred_pos / shred_ms / ms_fwd), the WS race trigger stays as the fallback (trigger
'ws'). Rows 'garm_ws_lag' (first WS push showing complete: ms after our shred trigger, or shred_fired false =
missed, e.g. a CPI-routed buy) and 'garm_shred_mig' (migration seen in shreds vs our trigger).
Env: GRAD_MODES complete,race | GRAD_COMPLETE_MAX_SOL 0.5 | GRAD_COMPLETE_SLIP_BPS 500 | GRAD_SOL 0.05 |
GRAD_SLIP_BPS 2000 | GRAD_MIN_CURVE_SOL 60 (skip near-empty curves) | GRAD_ARM_SEED_SOL 85 / GRAD_SEED_TOK 2.069e8 (min_out price, calibrate from the dry sims) |
GRAD_PRIORITY_MICRO 2000000 | GRAD_CU_COMPLETE 600000 | GRAD_CU_CRANK 450000 | GRAD_HOLD_S 300 | GRAD_MAX_TRADES 3 |
GRAD_MAX_LOSS_SOL 0.05 | GRAD_RESERVE_SOL 0.01 | GRAD_ROUTES jito,sender,staked | GRAD_TIP_JITO_SOL / _SENDER_SOL.
12-19 ride filter: GRAD_RTS 1 (page each watched curve's whole history, grad_rts.py) | GRAD_RIDE_MAX_RTS 0 (log only;
e.g. 0.30 = skip ride fires whose round_trip_share is above it) | GRAD_RIDE_RTS_UNKNOWN skip|fire (history not done) |
GRAD_RTS_THREADS 6 / _CHUNKS 6 / _LIMIT 250 / _TAIL_S 3 / _TAIL_SOL 3 / _DIR. CLI: grad_arm.py rts MINT.
12-19 credits: GRAD_RTS_START_SOL 3 (load from <= this left, at least cap + 0.5), GRAD_RTS_MAX_CREDITS 3000 per curve
(capped -> rts unknown), GRAD_RTS_DAY_CREDITS 150000 per UTC day, tail only after a WS push changed the curve.
GRAD_SPLIT 1 (12-17 default: ONE Jito bundle, race = crank tx + buy tx, complete = curve tx + crank tx + buy tx;
one tx overflowed the 64-entry instruction trace; non-bundle routes skipped; 0 = old single tx) |
GRAD_CU_BUY 200000 | GRAD_CU_CURVE 200000 (GRAD_CU_CRANK = the crank tx in bundle mode).
Ride (12-17 Jerome, DRY ONLY): GRAD_MODES=ride = complete the curve with a plain curve buy (curve tx + Jito tip, no
crank: 'no incentive to be the migrator'); holders are frozen until a bot migrates; we'd sell the moment the
migration shows in shreds. Dry row 'garm_ride': did a migration come within GRAD_RIDE_WATCH_S (900), how long
after the outside completion (slots), big buy in the migration's bundle, bag priced (vault + boost) at the opening
state / right behind the migration's bundle / after the migration slot; summary block '== ride'.
ARMED ride (12-17 ~21:35, Jerome 'arm it and go'): curve tx as a Jito bundle; once our bag lands wait up to
GRAD_RIDE_WAIT_S (180) for a bot's migration (shred, else pool poll) and sell the whole bag at once: one tx with a
Sender tip + Jito tip, resent every 50 ms to staked + Sender, fresh tx at 2x fee each new slot, Jito <= 1/s
(GRAD_RIDE_SELL_MAX_S 20); no migration -> ONE Jito bundle [MigrateV2 tx, sell tx] rebuilt each ~1 s for
GRAD_RIDE_CRANK_MAX_S 30 ('we migrate and dump immediately'), then plain fan-out sells. Row garm_trade ride=true
(exit bot_migrated / self_crank, mig_seen, sell.sold_by, bag_left), garm_ride_after (ride_states of the pool).
"""
from __future__ import annotations

import base64
import json
from collections import Counter
import os
import queue
import random
import socket
import statistics
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:  # box-flat
    import creation_probe as cp  # type: ignore
    import grad_crank as gc  # type: ignore
    import grad_curve as gcv  # type: ignore
    import grad_probe as gp  # type: ignore
    import grad_rts as grts  # type: ignore
except ImportError:  # pragma: no cover - repo
    from tradingbot import creation_probe as cp  # type: ignore
    from tradingbot import grad_crank as gc  # type: ignore
    from tradingbot import grad_curve as gcv  # type: ignore
    from tradingbot import grad_probe as gp  # type: ignore
    from tradingbot import grad_rts as grts  # type: ignore
try:  # 12-22 direct QUIC send to the slot leaders (aioquic; module stays importable without it)
    import leader_send as lsend  # type: ignore
except ImportError:
    try:
        from tradingbot import leader_send as lsend  # type: ignore
    except ImportError:
        lsend = None
try:  # 12-23 per-coin block list (dashboard Block button / box command); optional so an old box copy still runs
    import grad_blocks as gblk  # type: ignore
except ImportError:
    try:
        from tradingbot import grad_blocks as gblk  # type: ignore
    except ImportError:
        gblk = None
try:  # 12-17 local mainnet fork (LiteSVM): curve tx then crank tx, sequentially
    import grad_fork as gfork  # type: ignore
except ImportError:  # pragma: no cover - repo
    try:
        from tradingbot import grad_fork as gfork  # type: ignore
    except ImportError:
        gfork = None

_env = cp._env
TRANSFER_MIN_SOL = 0.05         # 12-20: wallet change between trades >= this = a transfer, not P&L
TRANSFER_S = 60.0              # 12-26 free plan: was 5 s (17k credits/day); how often the armed sniper reads the wallet between trades
CURVE_FEE_BPS = 125            # estimate (protocol + creator); the tx caps the spend with max_sol_cost
NOT_COMPLETE = '"Custom": 6006'   # pump BondingCurveNotComplete in a simulateTransaction err
RESIM_WAITS = (0.4, 0.8, 2.0)    # seconds between diagnostic re-sims (cumulative 0.4 / 1.2 / 3.2 s)
STALE_S = 2.0                  # a push that waited longer than this in the queue never fires
OLD_POOL_SLOTS = 150           # race: pool with a tx this many slots before the push = migrated long ago, skip
# 12-17 shred trigger (Jerome: 'that was what we were supposed to be building'): the dip runner's grad_watch hook
# forwards every top-level pump curve buy + migration seen in shreds to 127.0.0.1:GRAD_SHRED_PORT (UDP). A buy that
# covers a watched curve's remaining tokens fires the race bundle at once (curve completes in that tx). 0 = off.
SHRED_PORT_DEFAULT = 47311
# 12-17 (box: first race fired from WS with 0 shred buys seen on that curve):
# - GRAD_NEAR_BYTE29 24 (~10.8 SOL from completion, was 4 = ~1.8): a final buy bigger than the window completed the
#   curve before its first WS push, so the shred trigger never watched it. Prep-ahead only within GRAD_PREP_SOL 3.
# - CPI touches: the watched curves go to GRAD_WATCH_FILE; grad_watch forwards any tx that lists one without a
#   top-level pump instruction (router CPI, amount unknown). Race fires on such a touch when <= GRAD_TOUCH_RACE_SOL
#   is left (a speculative bundle: if that tx did not complete the curve, the crank fails and the bundle never lands).
# - every unwatched shred curve buy of the last RECENT_S is kept, so a WS-only race row says whether the completing
#   buy was top-level but unwatched (window) or never seen (CPI / not in shreds).
NEAR_BYTE29 = 24
PREP_SOL = 3.0
TOUCH_RACE_SOL = 2.0
BIG_BUY_SOL = float(os.environ.get("GRAD_BIG_BUY_SOL", "5"))  # first buy this size in the migration slot = rode it
FALSE_FIRE_SLOTS = int(os.environ.get("GRAD_FALSE_FIRE_SLOTS", "10"))   # WS push this many slots after a shred fire
                                                                       # with the curve still not complete = false fire
RECENT_S = 30.0
# 12-17 ride mode (Jerome): complete the curve with a plain buy (holders are frozen: a complete curve can't be sold
# on), never crank, and sell into the pool the moment a bot's migration shows. Dry row 'garm_ride' waits up to
# GRAD_RIDE_WATCH_S for the migration (shreds, else the pool account appearing), then prices our bag on the pool's
# first post-migration states (vault + boost virtual quote).
RIDE_WATCH_S = float(os.environ.get("GRAD_RIDE_WATCH_S", "900"))
HOLD_AFTER_S = tuple(float(x) for x in os.environ.get("GRAD_HOLD_AFTER_S", "5,15,30,60,120,300,600,900").split(","))
# 12-26 (Jerome, hold 900 s): hold-after also at +600 / +900 s (two more reads, ~20-40 credits per trade)
# 12-17 Jerome: 'stats to see what would have happened after we sell our bag' (hold-after, info only)
RIDE_SETTLE_S = 20.0           # wait after the migration is seen before reading its txs (confirmed)
RIDE_BUNDLE_MAX = 4            # txs right behind the migration in the block counted as its bundle
# 12-17 ~21:30 Jerome ARMED ride: after our completing buy lands, wait up to GRAD_RIDE_WAIT_S (180, 'if they can't
# sell give it a few minutes') for a bot's migration, sell at once fanned out (staked + Sender + Jito); none ->
# 'we migrate and dump immediately': ONE Jito bundle [crank tx, our sell tx + tip], resent each slot.
RIDE_WAIT_S = 180.0
# 12-17 Jerome ('if these numbers are right we should be holding longer'): seconds to hold the bag after a BOT's
# migration before the sell fan-out (self-crank still dumps at once). 0 = off (default).
RIDE_HOLD_S = 0.0
# 12-18 Jerome (TP grid: floor TP +20% / 120 s best, median +2.5%; [all] top median): during the hold after a BOT's
# migration, sell the moment the bag's value (sold into vault + boost reserves at the pool fee) reaches our buy cost
# x (1 + TP); else sell at GRAD_RIDE_HOLD_S. 0 = off. Pool vaults + pool account read every RIDE_TP_POLL_S.
# 12-18 05:10 Jerome: 'not into the 20% take profit', 'target 1 minute hold with a 20% SL', 'no TP' -> TP default 0,
# STOP LOSS default 20: during the hold, sell the moment the bag's value <= buy cost x (1 - SL). Both only act with
# GRAD_RIDE_HOLD_S > 0 (Jerome's run: GRAD_RIDE_HOLD_S=60).
RIDE_TP_PCT = 0.0
RIDE_SL_PCT = 20.0
# 12-19 Jerome (gradfilter exits2: hold 30 s, SL 15, trail 10 = best robust cell): TRAILING stop, sell when the bag's
# value falls TRAIL % below the highest value seen in earlier reads of the hold; armed only once that peak is above
# buy cost (as in gradfilter.exit_rule). 0 = off.
RIDE_TRAIL_PCT = 0.0
# 12-26 Jerome ('only turned on once we'll be in profit from it ... aim to turn it on at +40%'): with GRAD_TRAIL_ARM_PCT
# set (> 0) the trail (ride AND crew) arms only once a read's value reaches that % over buy cost (the % prices the whole
# bag sold into the pool, impact + pool fee, vs wallet SOL out); trail 25 armed at +40% -> earliest trail level +5%.
# Until then only SL and the hold apply. 0 = old rule (armed once the peak is above cost).
TRAIL_ARM_PCT = 0.0
RIDE_SL_DELAY_S = 0.0   # 12-19 Jerome (gradfilter sldelay D 2 s): SL checked only from this many s into the hold
RIDE_TP_POLL_S = 0.15
# 12-26 (Jerome, hold 900 s + dashboard Close): during the hold, read our bag every RIDE_BAG_CHECK_S; two zero reads
# in a row (a failed read never counts) = the bag was sold outside (dashboard Close / sellbag) -> end the hold, book
# that sale, free the ride lock. 0 = off. 1 credit per read (~450 per 900 s hold at 2 s).
RIDE_BAG_CHECK_S = 2.0
# 12-26 free plan: pool reads failing this long in a row during the hold (429s) -> sell now instead of riding
# blind to the backstop (which "blind"). 0 = off.
RIDE_BLIND_S = 0.0             # 12-26 Jerome: off by default ('I don't need that')
RIDE_PATH_MAX = 2000               # price path rows kept per hold; past it the path is thinned to every 2nd, 4th... read
TRADE_FLAG = "grad-trade-open.json"  # 12-26: {open, t} every 0.5 s, so gradlive slows down while a trade is open
RPC_MIN_FILE = "grad-rpc-min.jsonl"    # 12-26: one line a minute: requests, HTTP status counts, history errors
RIDE_BAG_WAIT_S = 6.0      # 12-18 H7Y2: our buy landed but the first balance read said 0 (node behind) -> bag never sold
RIDE_FAST_READ_S = 1.5        # 12-23 bail: one curve + bag read at minContextSlot = our landing slot, retried this long
RIDE_FAST_READ_STEP_S = 0.03  # retry step while the node has not processed our landing slot yet
RIDE_SELL_MAX_S = 20.0         # fan-out sell: resend 50 ms, fresh tx + Jito each new slot at 2x fee (cap 8x)
RIDE_CRANK_MAX_S = 30.0        # self-crank bundle resent each slot for this long, then plain fan-out sells
RIDE_JITO_GAP_S = 1.0          # Jito default rate limit ~1 req/s per IP
RIDE_MIN_SOL = 0.05           # 12-17: skip dust ride completions (fees > any gain); GRAD_RIDE_MIN_SOL
RIDE_HEADROOM_PCT = 10.0      # 12-20 Jerome: ask this % more tokens than the remainder (partial_fill fills what is
                               # left), max_sol_cost = cost of that bigger ask, so a stale push can't leave tokens
RIDE_SHRED = 1                 # 12-20 Jerome ('firing earlier should be enough'): ride buys also fire from shreds
# 12-21 Jerome CREW tester: a bundle crew completes the curve with fixed buys (81miJpcp 3.484, AoYJAEAr 3.583,
# DnbG8GxY 4.777 SOL + a changing first buyer who also pays the migration) and migrates in the SAME slot; every
# one of their pools we missed pumped. Buy GRAD_CREW_SOL on the new pool right after the migration shred, ride exit.
CREW_WALLETS = "81miJpcp,AoYJAEAr,DnbG8GxY"    # prefixes (8 chars) of the crew's completing-buy wallets
CREW_SOL = 0.5
def crew_big_guard(st, lam, big_sol):
    """Tokens our buy gets AFTER a pool buy of big_sol SOL landed ahead on the seed state: min_out at this value
    makes our buy fail (pumpswap slippage, fee only) whenever >= big_sol went in ahead of us."""
    big = int(big_sol * 1e9)
    b, q = st["reserves"]
    got = cp.expected_tokens(st, big)
    st2 = dict(st, reserves=(b - got, q + big) if st["token_is_base"] else (q + big, b - got))
    return max(1, cp.expected_tokens(st2, lam))


POOL_OPEN_SOL = 85.005                          # pool quote + boost right after a standard migration (curve real SOL)
CREW_SETTLE_WAIT_S = 20.0                       # ride P&L waits this long for crew txs to be booked
CREW_TX_WAIT_S = 20.0                           # crew ledger: getTransaction polled this long per landed tx
CREW_FILL_WAIT_S = 2.0                         # paper stop fill: wait up to this for a pool read past the trip slot
CREW_SLOTS_KEPT = 6                            # slots of forwarded curve buys kept for the crew check
RIDE_SENDER_TIP = 5_000        # lamports, Helius Sender swqos_only minimum
CREW_LATE_WATCH_S = 90.0       # 12-23 crew buy never seen landing: watch its status this long (blockhash life ~150 slots)
CREW_HOLD_AGE_S = 45.0        # 12-26 crew top10 / top1 from balances: newest read taken BEFORE the migration, at most this old
HOLDERS_MAX_AGE_FAR_S = 120.0  # 12-26 ~06:20 balance reads up to this old are used with tokens bought since added
CREW_POLL_S = 0.5             # 12-26 crew SL / trail poll (the ride keeps GRAD_RIDE_TP_POLL_S: both share GRAD_RPC_RPS)
CREW_FLIP_CHECK_S = 2.0       # 01-02 coin flip 'no': read the pool this long after that attempt (did it migrate?)
CREW_POOL_AGE_WAIT_S = 0.08    # 12-23 shred-fire crew: wait at most this long (after signing) for the pool-age read
RIDE_BUY_RESEND_S = 3.0        # ride curve buy resent to staked + Sender every 50 ms until it lands or this long
# 12-21 Jerome (crewlat1: we sign ~2 ms after the migration shred but land ~145-545 ms later; bots ~90 ms ahead):
# the buy went to staked, waited for its reply (~30 ms), only then to Sender; and the send thread's keep-alive
# connection was never warmed (the keep-warm thread has its own). Sender also ran through beta.helius-rpc.com, not
# a regional endpoint. Now: one long-lived lane thread per route, each with its own warm connection (staked getHealth
# every GRAD_WARM_STAKED_S, Sender GET /ping every GRAD_WARM_SENDER_S; Helius: ping when idle > 5 s), a send is
# queued on every lane at once. Sender default = Frankfurt regional HTTP endpoint (no API key in the URL: plain HTTP).
SENDER_URL_DEFAULT = "http://fra-sender.helius-rpc.com/fast?swqos_only=true"
SENDER_REGIONS = {"fra": "fra-sender", "ams": "ams-sender", "lon": "lon-sender", "ewr": "ewr-sender",
                  "slc": "slc-sender", "sg": "sg-sender", "tyo": "tyo-sender"}
WARM_STAKED_S = 15.0
WARM_SENDER_S = 4.0
SENDER_RESEND_GAP_S = 0.25     # 12-23: Helius Sender default limit 5 sendTransaction/s per project
_LANES_LOCK = threading.Lock()


_LOCAL = threading.local()      # 12-26: per-thread RPC priority ('lo' = background reads)


class CrewSlots:
    """01-01 Jerome 'max 2 open trades': the bundle tester's open-bag slots (GRAD_CREW_MAX_OPEN, default 1). Same
    calls as the threading.Lock it replaces (acquire(blocking=False) / release / locked), locked() = any bag open."""
    def __init__(self, n=1):
        self.n = max(1, int(n))
        self.open = 0
        self._l = threading.Lock()

    def acquire(self, blocking=False):
        with self._l:
            if self.open >= self.n:
                return False
            self.open += 1
            return True

    def release(self):
        with self._l:
            if self.open <= 0:
                raise RuntimeError("release of an unused crew slot")
            self.open -= 1

    def locked(self):
        return self.open > 0


class RateGate:
    """12-26 (Jerome on the Helius free plan, 10 RPC requests/s): one token bucket for every RPC read grad_arm makes
    (grad_rts history included). Trade reads ('hi': pool polls, bag checks, sell status) take any token; background
    reads ('lo': history loads, paper trades, after-trade stats, sweeps, wallet watch) only while the bucket holds
    more than `reserve` tokens when a trade is open (trade_open()), so they never starve the open trade.
    rps <= 0 = off (no waits). Sends (staked / Sender lanes) are not gated here."""

    def __init__(self, rps, trade_open=lambda: False, reserve_frac=0.5, clock=time.monotonic, sleep=time.sleep,
                 burst=None):
        self.rps = float(rps)
        # 12-26: burst = bucket size; with burst = rps one second could carry 2 x rps (a full bucket + the refill)
        self.cap = max(1.0, float(burst)) if burst else max(1.0, self.rps)
        self.tokens = self.cap
        self.reserve = self.cap * reserve_frac
        self.trade_open, self.clock, self.sleep = trade_open, clock, sleep
        self.t = clock()
        self.lock = threading.Lock()
        self.waits = {"hi": 0, "lo": 0}
        self.taken = {"hi": 0, "lo": 0}

    def take(self, hi=True, prio=False):
        """prio (12-26 ~06:20, balance reads): a background read that goes before plain background reads (history
        pages): those wait while any prio read is waiting. The open trade's reserve applies to both."""
        if self.rps <= 0:
            return 0.0
        k, waited = ("hi" if hi else "lo"), 0.0
        pw = prio and not hi
        if pw:
            with self.lock:
                self.prio_wait = getattr(self, "prio_wait", 0) + 1
        try:
            while True:
                with self.lock:
                    now = self.clock()
                    self.tokens = min(self.cap, self.tokens + (now - self.t) * self.rps)
                    self.t = now
                    floor = 0.0 if hi or not self.trade_open() else self.reserve
                    yield_ = not hi and not prio and getattr(self, "prio_wait", 0) > 0
                    if self.tokens - 1.0 >= floor and not yield_:
                        self.tokens -= 1.0
                        self.taken[k] += 1
                        if waited:
                            self.waits[k] += 1
                        return waited
                    need = (floor + 1.0 - self.tokens) / self.rps
                d = min(max(need, 0.005), 0.25)
                self.sleep(d)
                waited += d
        finally:
            if pw:
                with self.lock:
                    self.prio_wait -= 1


# 12-26 (sniper died at start on one HTTP 429 in refresh_nonce): which RPC failures are worth a retry
RPC_RETRY_STATUS = (429, 500, 502, 503, 504)
RPC_TRIES = 3                  # while running: 3 tries (waits 0.25 + 0.5 s), then the caller's own error path
RPC_BOOT_TRIES = 12            # at start: waits double from 0.5 s up to 30 s (~3 min in all) before giving up
SWEEP_RPS = 1.0                # 12-26: start sweep pace (was unpaced: 23 pages in 1.5 s, then a 429)
RESCUE_S = 900.0               # 12-26: a ride trade that errors with a bag held keeps trying to sell it this long


def rpc_transient(e):
    """True for an RPC error a retry can fix: HTTP 429 / 5xx, a dropped or timed-out connection, a JSON-RPC
    'rate limited' error (Helius -32429)."""
    import http.client as _hc
    if type(e).__name__ == "HttpStatusError":       # by name: tests / box can load creation_probe twice
        st = getattr(e, "status", None)
        return st in RPC_RETRY_STATUS or (isinstance(st, int) and st >= 500)
    if isinstance(e, (OSError, _hc.HTTPException, TimeoutError)):
        return True
    if isinstance(e, RuntimeError):
        t = str(e).lower()
        return "429" in t or "rate limit" in t or "too many requests" in t
    return False


def rpc_lo(fn):
    """Decorator: RPC calls made inside fn (in that thread) take the background lane of the RateGate."""
    def w(*a, **kw):
        prev = getattr(_LOCAL, "lo", False)
        _LOCAL.lo = True
        try:
            return fn(*a, **kw)
        finally:
            _LOCAL.lo = prev
    w.__name__, w.__doc__ = fn.__name__, fn.__doc__
    return w


class Lane:
    """One route: own thread, own persistent connection, FIFO of sendTransaction posts. Resends are dropped while
    the lane is backlogged (a newer copy follows 50 ms later anyway); first sends never are."""

    def __init__(self, name, url, warm_s, clock=time.time, timeout=4.0, poster=None):
        """poster: tests only, post(url, payload) used inline (no thread, no warm)."""
        import http.client
        import urllib.parse
        self._hc = http.client
        self.name, self.url, self.warm_s, self.clock, self.timeout = name, url, warm_s, clock, timeout
        u = urllib.parse.urlsplit(url)
        self.scheme, self.netloc = u.scheme, u.netloc
        self.path = (u.path or "/") + ("?" + u.query if u.query else "")
        self.q = queue.Queue()
        self.conn = None
        self.last_use = 0.0
        self.warms = self.warm_errs = self.sends = self.dropped = 0
        self.last_warm_ms = None
        self.poster = poster
        self.min_gap_s = SENDER_RESEND_GAP_S if name == "sender" else 0.0
        self.last_resend = 0.0
        if poster is None:
            threading.Thread(target=self._run, daemon=True, name="lane-" + name).start()

    def _req(self, method, path, body=None):
        hdr = {"Content-Type": "application/json"} if body is not None else {}
        for attempt in (0, 1):
            if self.conn is None:
                cls = self._hc.HTTPSConnection if self.scheme == "https" else self._hc.HTTPConnection
                self.conn = cls(self.netloc, timeout=self.timeout)
            try:
                self.conn.request(method, path, body, hdr)
                r = self.conn.getresponse()
                data = r.read()
                self.last_use = self.clock()
                return r.status, data
            except (self._hc.HTTPException, OSError):
                try:
                    self.conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self.conn = None
                if attempt:
                    raise

    def warm(self):
        t, self.last_warm_ms = self.clock(), None
        try:
            if self.name == "sender":
                self._req("GET", "/ping")
            else:
                self._req("POST", self.path, json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getHealth"}).encode())
            self.warms += 1
            self.last_warm_ms = round(1000 * (self.clock() - t), 1)
        except Exception:  # noqa: BLE001
            self.warm_errs += 1

    def send(self, raw, done=None):
        if done is None:
            if self.min_gap_s and self.clock() - self.last_resend < self.min_gap_s:
                self.dropped += 1   # 12-23: Sender starts at 5 sendTransaction/s per project: resend <= 4/s
                return
            if self.poster is None and self.q.qsize() > 0:
                self.dropped += 1
                return
            self.last_resend = self.clock()
        if self.poster is not None:
            return self._post(raw, done, self.clock())
        self.q.put((raw, done, self.clock()))

    def _post(self, raw, done, t_put):
        t = self.clock()
        out = {"route": self.name, "q_ms": round(1000 * (t - t_put), 1)}
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                               "params": [raw, {"encoding": "base64", "skipPreflight": True, "maxRetries": 0}]})
            if self.poster is not None:
                res = self.poster(self.url, json.loads(body))
            else:
                status, data = self._req("POST", self.path, body.encode())
                out["http"] = status
                try:
                    res = json.loads(data) if data else {}
                except ValueError:
                    # 12-23: Sender answered with a non-JSON body: keep the status and the text
                    out["body"] = (data or b"")[:200].decode("utf-8", "replace")
                    raise ValueError("HTTP %s non-JSON body: %s" % (status, out["body"][:120]))
                if status != 200 and not (res or {}).get("error"):
                    res = dict(res or {}, error="HTTP %s" % status)
            err = (res or {}).get("error")
            out.update({"sig": (res or {}).get("result"),
                        "error": err.get("message") if isinstance(err, dict) else err})
        except Exception as e:  # noqa: BLE001
            out["error"] = repr(e)[:160]
        out["ms"] = round(1000 * (self.clock() - t), 1)
        self.sends += 1
        if done:
            done(out)

    def _run(self):
        self.warm()
        while True:
            try:
                raw, done, t_put = self.q.get(timeout=0.5)
            except queue.Empty:
                if self.warm_s and self.clock() - self.last_use >= self.warm_s:
                    self.warm()
                continue
            self._post(raw, done, t_put)


def sender_url_from_env():
    """12-23: default back to the global Sender endpoint with our key (beta.helius-rpc.com/fast, the URL that
    worked 12-17..12-21); every send to the regional http://fra-sender.../fast since 12-22 came back as a non-JSON
    body. GRAD_SENDER_URL fra / ams / ... = regional, 'beta' = global, a full URL as given, off = no Sender."""
    v = os.environ.get("GRAD_SENDER_URL", "").strip()
    if not v or v.lower() == "beta":
        k = os.environ.get("HELIUS_MAIN_KEY") or os.environ.get("HELIUS_API_KEY")
        return ("https://beta.helius-rpc.com/fast?api-key=%s&swqos_only=true" % k) if k else SENDER_URL_DEFAULT
    if v.lower() in ("off", "0", "none"):
        return None
    if v in SENDER_REGIONS:
        return "http://%s.helius-rpc.com/fast?swqos_only=true" % SENDER_REGIONS[v]
    return v


WATCH_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "grad-watched.txt")
# 12-19 Jerome (DexScreener 99% curves missing from our card): Helius pushes a curve only when it CHANGES, so a curve
# idle inside the window since grad_arm started was never seen (and rts never loaded before its wake-up buy). The
# sweep reads every curve in the window with getProgramAccounts (same filters as the WS) at start and every
# GRAD_SWEEP_S, seeds cstate / grad-watched.txt / prep / rts for open SOL curves; it never queues a decide (a trade
# still needs a real push), so a swept curve fires only on its next trade, with rts already loaded. getProgramAccountsV2
# (paged) with complete == 0 added: byte29 0 alone matches every completed curve (Helius refused plain gPA, 10M+).
SWEEP_S = 0.0                 # GRAD_SWEEP_S: repeat every N s (0 = start only; 12-19 a full scan = ~3,500 pages)
SWEEP_MAX = 2000              # GRAD_SWEEP_MAX: seed at most this many curves per sweep, closest to completion first
MAX_CURVE_SOL = 200.0         # GRAD_SWEEP_MAX_CURVE_SOL: > this SOL at completion = non-standard curve, not seeded


BUNDLE_TX_NAMES = {2: ("crank", "buy"), 3: ("curve", "crank", "buy")}
COMPLETE_ONLY_NAMES = ("curve", "crank")    # 12-17 complete without the pool buy (GRAD_COMPLETE_POOL_BUY 0)  # 12-17 Jito bundle split (Jerome)
NO_NONCE_WAIT_S = 95.0  # 12-17: Jito-only complete tx signs on a recent blockhash; watch it until the hash expires


def curve_of(mint):
    """pump bonding-curve PDA of a mint."""
    return cp.pda([b"bonding-curve", cp.key(mint)], gc.PUMP)


def token_amount(raw):
    """SPL / Token-2022 token account amount (u64 at 64)."""
    return int.from_bytes(raw[64:72], "little") if raw and len(raw) >= 72 else None


def bail_timing(landed, sell, t_land, fast):
    """12-23 curve_not_complete bail timing (pure): ms from our buy's landing seen to the first sell sent and to the
    sell seen landed, and the same in slots (landing slot -> sell sent slot / sell landed slot)."""
    landed, sell = landed or {}, sell or {}
    seen = landed.get("seen") or t_land
    out = {"fast": bool(fast), "land_slot": landed.get("slot"), "send_slot": sell.get("send_slot_real"),
           "sell_slot": sell.get("sell_slot")}
    if sell.get("t_first_send") is not None and seen is not None:
        out["ms_seen_to_send"] = round((sell["t_first_send"] - seen) * 1000, 1)
    if sell.get("t_landed_seen") is not None and seen is not None:
        out["ms_seen_to_sell_seen"] = round((sell["t_landed_seen"] - seen) * 1000, 1)
    if out["land_slot"] and out["sell_slot"]:
        out["slots_land_to_sell"] = out["sell_slot"] - out["land_slot"]
    if out["land_slot"] and out["send_slot"]:
        out["slots_land_to_send"] = out["send_slot"] - out["land_slot"]
    return out


def decide(c, fired, modes, complete_max_sol, curve, min_curve_sol=0.0):
    """Which trigger (if any) this curve state fires: 'complete', 'race' or None. Pure.
    12-17: curves whose real SOL at completion is under min_curve_sol (GRAD_MIN_CURVE_SOL 60) are skipped: box dry
    run saw 'completing' curves holding 0.37-0.47 SOL whose pools ended with 0.08 SOL (tokens 161-200x the seed)."""
    if c["complete"]:
        if ("race" in modes and c["real_quote"] > 0 and c["real_quote"] >= min_curve_sol * 1e9
                and (curve, "race") not in fired):
            return "race"
        return None
    rem = gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9
    if c["real_quote"] / 1e9 + rem < min_curve_sol:
        return None
    for m in ("ride", "complete"):     # 12-17 ride: complete with a plain curve buy, no crank (DRY only)
        if m in modes and 0 < rem <= complete_max_sol and (curve, m) not in fired:
            return m
    return None


CURVE_VT_END = 1_073_000_000.0 - 793_100_000.0      # standard pump curve at completion (tokens, ui)
CURVE_VQ_END = 1_073_000_000.0 * 30.0 / CURVE_VT_END  # ~115.0 virtual SOL


def window_sol(nb):
    """SOL (fee incl.) to finish a standard curve with real_token just under the WS filter edge nb x 2^40 raw."""
    x = nb * 2 ** 40 / 1e6
    return CURVE_VQ_END * (1 - CURVE_VT_END / (CURVE_VT_END + x)) * (1 + CURVE_FEE_BPS / 1e4)


def near_byte29_for(sol):
    """Smallest GRAD_NEAR_BYTE29 whose WS window covers `sol` SOL from completion."""
    nb = 1
    while window_sol(nb) < sol and nb < 255:
        nb += 1
    return nb


def predict_after_buy(c, kind, a0, fee_bps=CURVE_FEE_BPS):
    """Curve after one curve buy (constant product on virtual reserves). kind 'tok' = a0 tokens, 'sol' = a0
    lamports spendable incl. the fee estimate. Partial fill caps tokens at real_token. Estimate: fee split and
    same-slot order unknown."""
    vt, vq, rt = c["virtual_token"], c["virtual_quote"], c["real_token"]
    if kind == "tok":
        tok = min(int(a0), rt)
    else:
        net = int(a0) * 10_000 // (10_000 + fee_bps)
        tok = min(rt, vt - (vt * vq) // (vq + net) if vq + net > 0 else 0)
    if tok <= 0 or vt <= tok:
        return dict(c)
    sol = vq * tok // (vt - tok) + 1
    out = dict(c, virtual_token=vt - tok, virtual_quote=vq + sol, real_token=rt - tok, real_quote=c["real_quote"] + sol)
    if out["real_token"] <= 0:
        out["complete"] = True
    return out


def ride_mig_stale(m, after_slot=None, after_t=None):
    """12-26: True when a shred migration was seen before our ride buy (a failed early attempt). Slots decide when
    both are known (same slot = can be real, behind our buy); else the time it was seen vs when we fired."""
    if not m:
        return False
    if after_slot and m.get("slot"):
        return int(m["slot"]) < int(after_slot)
    if after_t and m.get("t") is not None:
        return float(m["t"]) < float(after_t)
    return False


def ride_ask(c, headroom_pct, slip_bps, fee_bps=CURVE_FEE_BPS):
    """12-20 Jerome (no-bag / curve-not-complete ride buys): (amount, max_sol_cost, headroom_tokens) for the ride's
    completing buy_v2. headroom = real_token x (1 + H%) priced on the same virtual reserves (constant product) + fee
    + slip; amount = the larger of that and req_token (a shred fire asks the PRE-buy remainder). buy_v2 is sent with
    partial_fill on, so an ask above what is left should fill only the remainder (IDL arg; semantics checked with
    `grad_arm.py overbuy`). H = 0 gives exactly the old ask (real_token, complete_cost)."""
    vt, vq, rt = c["virtual_token"], c["virtual_quote"], c["real_token"]
    hr = rt * (10_000 + int(round(headroom_pct * 100))) // 10_000
    hr = min(hr, vt - 1) if vt > 1 else hr
    if rt <= 0 or hr <= 0:
        return c.get("req_token", rt), 0, 0
    lam = vq * hr // (vt - hr) + 1
    max_cost = lam * (10_000 + fee_bps) // 10_000 * (10_000 + slip_bps) // 10_000
    return max(int(c.get("req_token", rt)), hr), max_cost, hr


def shred_cap_ask(c_pre, c_post, cap_sol, headroom_pct, slip_bps, fee_bps=CURVE_FEE_BPS):
    """12-20 (5 of 5 shred ride fires since the 4.0 cap re-arm failed 6002: the shred buy we predicted on never
    landed ahead of ours, the curve still held 4.9-5.9 SOL and our ask, priced on the post-buy prediction, cost more
    than its cap; Jerome: 'good idea, we knew the shreds would be unreliable on reserves'). (amount, max_sol_cost):
    ask the tokens GRAD_COMPLETE_MAX_SOL buys on the LAST WS state (pre-buy), capped at what is left, max cost = their
    price + fee + slip. If the shred buy landed first, what is left costs <= cap and the ask covers it (partial_fill
    fills only the remainder, verified 12-20 overbuy sim); if it didn't, our buy still lands for <= cap and leaves the
    curve open (ride then bails or waits, GRAD_RIDE_OPEN_WAIT_S)."""
    vt, vq, rt = c_pre["virtual_token"], c_pre["virtual_quote"], c_pre["real_token"]
    net = int(cap_sol * 1e9) * 10_000 // (10_000 + fee_bps)
    tok = min(rt, vt - (vt * vq) // (vq + net)) if vq + net > 0 else rt
    if tok <= 0 or vt <= tok:
        return rt, 0
    lam = vq * tok // (vt - tok) + 1
    max_cost = lam * (10_000 + fee_bps) // 10_000 * (10_000 + slip_bps) // 10_000
    a2, m2, _ = ride_ask(c_post, headroom_pct, slip_bps, fee_bps)
    return max(tok, int(a2)), max(max_cost, int(m2))


def sim_view(v, me_pre, tok_dec=6):
    """simulateTransaction value -> compact dict (err, units, SOL spent, tokens out, crank no-op, log tail)."""
    logs = v.get("logs") or []
    accs = v.get("accounts") or []
    post_me = (accs[0] or {}).get("lamports") if accs else None
    tok = None
    if len(accs) > 1 and accs[1] and accs[1].get("data"):
        import base64
        tok = token_amount(base64.b64decode(accs[1]["data"][0]))
    text = " ".join(logs).lower()
    keep = [ln[:160] for ln in logs if any(w in ln.lower() for w in ("error", "failed", "already", "insufficient",
                                                                      "slippage", "exceed", "complete"))][:8]
    return {"err": v.get("err"), "units": v.get("unitsConsumed"),
            "sol_spent": (me_pre - post_me) / 1e9 if (post_me is not None and me_pre is not None) else None,
            "tokens": tok, "crank_noop": "already migrated" in text, "logs": keep or [ln[:160] for ln in logs[-4:]]}


def pool_first_txs(txs, pool, sigs=None):
    """getTransaction results (oldest first) -> [{slot, payer, sol_in, migration}] with the pool's WSOL change.
    12-17: + sig (when sigs given) and curve_buy_in_tx (the migration tx also ran a pump curve buy, i.e. one tx
    completed the curve AND migrated, the way our complete mode does)."""
    out = []
    for i, tx in enumerate(txs):
        if not tx:
            continue
        meta = tx.get("meta") or {}
        keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
        keys = [k.get("pubkey") if isinstance(k, dict) else k for k in keys]

        def wsol(bals):
            return sum(float((b.get("uiTokenAmount") or {}).get("amount") or 0) / 1e9 for b in bals or []
                       if b.get("owner") == pool and b.get("mint") == gc.WSOL)
        logs = " ".join(meta.get("logMessages") or [])
        row = {"slot": tx.get("slot"), "payer": keys[0] if keys else None, "err": bool(meta.get("err")),
               "sol_in": round(wsol(meta.get("postTokenBalances")) - wsol(meta.get("preTokenBalances")), 4),
               "migration": gc.PUMP in keys}
        if sigs is not None and i < len(sigs):
            row["sig"] = sigs[i]
        if row["migration"]:
            row["curve_buy_in_tx"] = ("Instruction: Buy" in logs) or ("Instruction: BuyV2" in logs)
            # 12-17 Jerome ('those pools won't actually migrate' in a dry run): the pool's reserves right after the
            # migration tx = the opening state before any outside buy, to price our bag with no big buy behind it
            ob = [int((b.get("uiTokenAmount") or {}).get("amount") or 0) for b in meta.get("postTokenBalances") or []
                  if b.get("owner") == pool and b.get("mint") != gc.WSOL]
            oq = [int((b.get("uiTokenAmount") or {}).get("amount") or 0) for b in meta.get("postTokenBalances") or []
                  if b.get("owner") == pool and b.get("mint") == gc.WSOL]
            if ob and oq:
                row["open_base"], row["open_quote"] = max(ob), max(oq)
        out.append(row)
    return out


def pool_states(txs, pool, sigs):
    """12-17 ride: pool's reserves AFTER each tx (post token balances owned by the pool): base (raw), quote
    (lamports), SOL in, migration flag. Failed / missing txs dropped."""
    out = []
    for i, tx in enumerate(txs):
        if not tx or (tx.get("meta") or {}).get("err"):
            continue
        meta = tx["meta"]
        keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
        keys = [k.get("pubkey") if isinstance(k, dict) else k for k in keys]

        def bal(bals, wsol):
            v = [int((b.get("uiTokenAmount") or {}).get("amount") or 0) for b in bals or []
                 if b.get("owner") == pool and (b.get("mint") == gc.WSOL) == wsol]
            return max(v) if v else None
        q1, q0 = bal(meta.get("postTokenBalances"), True), bal(meta.get("preTokenBalances"), True)
        out.append({"slot": tx.get("slot"), "sig": sigs[i] if i < len(sigs) else None, "payer": keys[0] if keys else None,
                    "migration": gc.PUMP in keys, "base": bal(meta.get("postTokenBalances"), False), "quote": q1,
                    "sol_in": round(((q1 or 0) - (q0 or 0)) / 1e9, 4)})
    return out


def _tx_pool_view(tx, pool, mint):
    """Pool reserves before/after one tx (token balances owned by the pool): base raw, quote lamports."""
    meta = (tx or {}).get("meta") or {}

    def bal(bals, m):
        v = [int((b.get("uiTokenAmount") or {}).get("amount") or 0) for b in bals or []
             if b.get("owner") == pool and b.get("mint") == m]
        return max(v) if v else None
    return {"b0": bal(meta.get("preTokenBalances"), mint), "q0": bal(meta.get("preTokenBalances"), gc.WSOL),
            "b1": bal(meta.get("postTokenBalances"), mint), "q1": bal(meta.get("postTokenBalances"), gc.WSOL)}


def _sell_pool(tx, mint, me):
    """The pool our sell traded with = owner (not us) of both a WSOL and a mint balance in the sell tx."""
    meta = (tx or {}).get("meta") or {}
    owners = {}
    for b in (meta.get("preTokenBalances") or []) + (meta.get("postTokenBalances") or []):
        if b.get("owner") and b.get("owner") != me:
            owners.setdefault(b["owner"], set()).add(b.get("mint"))
    c = [o for o, ms in owners.items() if gc.WSOL in ms and mint in ms]
    return c[0] if len(c) == 1 else None


def _received_sol(tx, me):
    """SOL our wallet got from the sell tx: lamport change + tx fee + our WSOL token balance change."""
    meta = (tx or {}).get("meta") or {}
    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    keys = [k.get("pubkey") if isinstance(k, dict) else k for k in keys]
    if me not in keys:
        return None
    i = keys.index(me)
    lam = (meta.get("postBalances") or [0] * (i + 1))[i] - (meta.get("preBalances") or [0] * (i + 1))[i]
    lam += meta.get("fee") or 0

    def wsol(bals):
        return sum(int((b.get("uiTokenAmount") or {}).get("amount") or 0) for b in bals or []
                   if b.get("owner") == me and b.get("mint") == gc.WSOL)
    return lam + wsol(meta.get("postTokenBalances")) - wsol(meta.get("preTokenBalances"))


def _sell_breakdown(tx, pool, me):
    """12-17 Jerome 'where did half of it go?': what left the pool's quote side in our sell besides what reached us.
    pool_fee = WSOL token increases on accounts owned by neither us nor the pool (protocol + creator fee recipients);
    tips = lamport increases on the Jito / Sender tip accounts (paid by us, not out of the bag)."""
    meta = (tx or {}).get("meta") or {}
    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    keys = [k.get("pubkey") if isinstance(k, dict) else k for k in keys]
    keys += ((meta.get("loadedAddresses") or {}).get("writable") or []) + \
        ((meta.get("loadedAddresses") or {}).get("readonly") or [])
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    tipset = set(gp.JITO_TIPS) | set(cp.SENDER_TIPS)
    tips = sum(max(0, post[i] - pre[i]) for i, k in enumerate(keys) if k in tipset and i < len(pre) and i < len(post))

    def wsol(bals):
        d = {}
        for b in bals or []:
            if b.get("mint") == gc.WSOL and b.get("owner") not in (me, pool):
                d[b.get("accountIndex")] = int((b.get("uiTokenAmount") or {}).get("amount") or 0)
        return d
    w0, w1 = wsol(meta.get("preTokenBalances")), wsol(meta.get("postTokenBalances"))
    fee = sum(max(0, v - w0.get(i, 0)) for i, v in w1.items())
    return {"pool_fee": fee, "tips": tips, "tx_fee": meta.get("fee") or 0}


def _pool_reads(rpc, pool, bt_hi, sell_slot, mint, n=25):
    """Newest successful pool tx at or before bt_hi whose post balances show BOTH pool reserves (a tx that only
    lists the pool, e.g. a router/arb that never touches the vaults, has none: skipped, was 'reserves unread')."""
    res = rpc("getTransactionsForAddress", [pool, {
        "transactionDetails": "full", "sortOrder": "desc", "limit": n, "encoding": "json",
        "maxSupportedTransactionVersion": 1, "filters": {"blockTime": {"lte": int(bt_hi)}, "status": "succeeded"}}]) or {}
    seen = 0
    for x in res.get("data") or []:
        if (x.get("meta") or {}).get("err"):
            continue
        seen += 1
        if (x.get("slot") or 0) < sell_slot:
            return x, None, seen
        v = _tx_pool_view(x, pool, mint)
        if v.get("b1") is not None and v.get("q1") is not None:
            return x, v, seen
    return None, None, seen


def pool_tx_times(rpc, pool, bt_lo, bt_hi, max_pages=30):
    """(blockTime, slot) of every successful pool tx in [bt_lo, bt_hi], paged with paginationToken (12-17 fix: one
    call stopped early, so the hold-after counts froze at 218 / 235). Returns (times, pages, complete)."""
    times, tok, pages = [], None, 0
    while pages < max_pages:
        q = {"transactionDetails": "signatures", "sortOrder": "asc", "limit": 1000,
             "filters": {"blockTime": {"gte": int(bt_lo), "lte": int(bt_hi)}, "status": "succeeded"}}
        if tok:
            q["paginationToken"] = tok
        res = rpc("getTransactionsForAddress", [pool, q]) or {}
        pages += 1
        data = res.get("data") or []
        times += [(x.get("blockTime"), x.get("slot")) for x in data if not x.get("err")]
        tok = res.get("paginationToken")
        if not tok or not data:
            return times, pages, True
    return times, pages, False


def hold_after(rpc, sell_sig, mint, me, delays=HOLD_AFTER_S, account=None):
    """12-17 Jerome: what would holding the bag past our sell have paid? Reads our landed sell tx (pool, tokens
    sold, pool reserves before it), then for each delay the pool's newest successful tx at or before sell time +
    delay (Helius getTransactionsForAddress, blockTime filter, 10 credits each; 12-17 fix: the first version paged
    getSignaturesForAddress newest-first and never reached the sell on busy pools, so every early delay read the
    sell itself, '0 txs'). The bag is priced into that tx's post reserves with our sell undone (base - our tokens,
    quote + what the pool paid out), and compared with the same pricing at the sell itself (ratio, so fees and
    the boost cancel): vs_sold_pct; gain_sol = what we received x that ratio. Others' flow taken as is."""
    tx = rpc("getTransaction", [sell_sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                           "commitment": "confirmed"}])
    if not tx or (tx.get("meta") or {}).get("err"):
        return {"hold_error": "sell tx not found / failed"}
    pool = _sell_pool(tx, mint, me)
    if not pool:
        return {"hold_error": "pool not found in the sell tx"}
    v = _tx_pool_view(tx, pool, mint)
    if None in v.values():
        return {"hold_error": "pool balances missing in the sell tx", "pool": pool}
    tok, paid = v["b1"] - v["b0"], v["q0"] - v["q1"]
    if tok <= 0 or paid <= 0:
        return {"hold_error": "sell tx did not move the pool as a sell", "pool": pool}
    vq = gc_pool_virtual_quote(account(pool, "confirmed")) if account else None
    boost = vq or 0
    got = _received_sol(tx, me)
    bd = _sell_breakdown(tx, pool, me)
    gross = paid - bd["pool_fee"]          # what the bag itself fetched (tips are paid whether we hold or not)
    val0 = cp.amount_out(tok, v["b0"], v["q0"] + boost, 0)
    out = {"pool": pool, "sell_sig": sell_sig, "sell_slot": tx.get("slot"), "sell_bt": tx.get("blockTime"),
           "sold_tokens": tok, "pool_paid_sol": round(paid / 1e9, 6),
           "sold_sol": round((got if got and got > 0 else paid) / 1e9, 6), "boost_sol": round(boost / 1e9, 4),
           "pool_fee_sol": round(bd["pool_fee"] / 1e9, 6), "tips_sol": round(bd["tips"] / 1e9, 6),
           "bag_gross_sol": round(gross / 1e9, 6),
           "unexplained_sol": round(((gross - bd["tips"]) - (got or 0)) / 1e9, 6) if got else None,
           "spot_px_sell": round((v["q1"] + boost) / v["b1"] / 1e3, 12) if v["b1"] else None,
           "val0_sol": round(val0 / 1e9, 6), "hold": []}
    bt0 = tx.get("blockTime")
    if not bt0 or not val0:
        out["hold_error"] = "no blockTime on the sell tx" if not bt0 else "zero reference value"
        return out
    # successful pool txs between the sell and the last delay (count only)
    times = None
    try:
        times, out["count_pages"], out["count_complete"] = pool_tx_times(rpc, pool, bt0, bt0 + max(delays))
    except Exception as e:      # noqa: BLE001
        out["count_error"] = repr(e)[:120]
    for d in delays:
        t = bt0 + d
        row = {"d": d}
        if times is not None:
            row["txs_since"] = sum(1 for bt, sl in times if bt is not None and bt <= t and (sl or 0) > out["sell_slot"])
        try:
            last, r, row["scanned"] = _pool_reads(rpc, pool, t, out["sell_slot"], mint)
        except Exception as e:  # noqa: BLE001
            row["err"] = repr(e)[:120]
            out["hold"].append(row)
            continue
        if last is None:
            row["err"] = "no pool tx with reserves at or before"
            out["hold"].append(row)
            continue
        row["slot"], row["bt"] = last.get("slot"), last.get("blockTime")
        if r is None:
            row["err"] = "newest reserve tx is before our sell"
        else:
            b, q = r["b1"] - tok, r["q1"] + paid
            if b <= 0:
                row["err"] = "base below our tokens"
            else:
                val = cp.amount_out(tok, b, q + boost, 0)
                ratio = val / val0
                row.update(quote_sol=round(r["q1"] / 1e9, 4), vs_sold_pct=round(100 * (ratio - 1), 2),
                           spot_px=round((r["q1"] + boost) / r["b1"] / 1e3, 12),
                           gain_sol=round(gross / 1e9 * (ratio - 1), 6))
        out["hold"].append(row)
    return out


def gc_pool_virtual_quote(raw):
    """pump_amm Pool.virtual_quote_reserves (boost), i128 at 245 (pumpswap_direct); None if the account is short."""
    if not raw or len(raw) < 261:
        return None
    return int.from_bytes(raw[245:261], "little", signed=True)


def trail_armed(peak_pct, arm_pct=0.0):
    """12-26 Jerome: trail armed once the peak (% over cost) reaches arm_pct (> 0); 0 = old rule (peak above cost)."""
    return peak_pct >= arm_pct if arm_pct and arm_pct > 0 else peak_pct > 0


def tp_value(tokens, base, quote, vq, fee_bps, cost_lam):
    """12-18 ride TP: (bag value in lamports sold into base / quote + boost at fee_bps, % vs cost_lam). Pure."""
    if not tokens or not base or quote is None:
        return None, None
    val = cp.amount_out(int(tokens), int(base), int(quote) + int(vq or 0), fee_bps)
    pct = 100.0 * (val - cost_lam) / cost_lam if cost_lam and cost_lam > 0 else None
    return val, pct


def slot_position(rpc, curve, mig_sig, mig_slot):
    """12-17 Jerome: 'we can sometimes land in the same slot if we see the completion early enough. How far after
    the completion in the slot did it land?' The completing tx = the newest successful curve tx before the
    winning migration (same slot: earlier in the block). Block positions from getBlock signatures (index in the
    block's tx list = execution order; Jito bundles sit together). Returns complete_* / mig_* / idx_gap."""
    out = {}
    sigs = rpc("getSignaturesForAddress", [curve, {"limit": 1000, "commitment": "confirmed"}]) or []
    blocks = {}

    def block(slot):
        if slot not in blocks:
            r = rpc("getBlock", [slot, {"encoding": "json", "transactionDetails": "signatures", "rewards": False,
                                        "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}]) or {}
            blocks[slot] = r.get("signatures") or []
        return blocks[slot]
    mb = block(mig_slot)
    mi = mb.index(mig_sig) if mig_sig in mb else None
    out.update(mig_idx=mi, mig_block_txs=len(mb))
    comp = None
    for s in sigs:                                   # newest first
        if s.get("err") or s.get("slot") is None or s["signature"] == mig_sig or s["slot"] > mig_slot:
            continue
        if s["slot"] == mig_slot and (mi is None or s["signature"] not in mb or mb.index(s["signature"]) > mi):
            continue
        comp = s
        break
    if comp:
        cb = block(comp["slot"])
        ci = cb.index(comp["signature"]) if comp["signature"] in cb else None
        out.update(complete_sig=comp["signature"], complete_slot=comp["slot"], complete_idx=ci,
                   complete_block_txs=len(cb), mig_after_complete_slots=mig_slot - comp["slot"])
        if comp["slot"] == mig_slot and ci is not None and mi is not None:
            out["idx_gap"] = mi - ci
    return out


CREW_WAIT_S = 600.0  # 01-01 wait rule: forget a waiting curve whose completion was not seen this long after its first attempt
CREW_COMP_SOL = 0.02  # chained shred buys leave <= this much SOL to complete = completion seen
CREW_SWAP_IX = 6     # crew buy tx: [cu limit, cu price, wsol ata, token ata, wrap, sync, SWAP, close, tip]


def crew_pool_missing(err):
    """Landing error = Anchor 3012 AccountNotInitialized at the pumpswap swap (the pool account doesn't exist)."""
    try:
        i, e = (err or {}).get("InstructionError") or (None, None)
        return int(i) == CREW_SWAP_IX and isinstance(e, dict) and e.get("Custom") == 3012
    except Exception:  # noqa: BLE001
        return False


class Arm(gp.GradProbe):
    """GradProbe's wallet / nonce / routes / sell, driven by curve pushes instead of the shred stream."""

    gate = None          # 12-26 RateGate (GRAD_RPC_RPS > 0), set in from_env_arm
    booting = True       # 12-26: long RPC retries until from_env_arm has finished starting up
    rpc_retries = None   # 12-26: transient RPC errors retried, by kind (shown in the minute line)

    def rpc(self, method, params, timeout_ok=True):
        """Gated RPC read. 12-26: a 429 / 5xx / dropped connection is retried with backoff (long at start, short
        while running) instead of raising straight away; Jerome's sniper died at start on one 429."""
        tries = RPC_BOOT_TRIES if self.booting else RPC_TRIES
        wait = 0.5 if self.booting else 0.25
        for i in range(tries):
            g = self.gate
            if g is not None:
                g.take(hi=not getattr(_LOCAL, "lo", False))
            try:
                return super().rpc(method, params, timeout_ok)
            except Exception as e:      # noqa: BLE001
                if i == tries - 1 or not rpc_transient(e):
                    raise
                if self.rpc_retries is None:
                    self.rpc_retries = Counter()
                self.rpc_retries[getattr(e, "status", None) or type(e).__name__] += 1
                if self.booting:
                    self.log("[garm] start: %s failed (%s), retry in %.1f s" % (method, repr(e)[:80], wait))
                self.sleep(wait)
                wait = min(wait * 2, 30.0)

    def post_retry(self, url, payload, tries=6, lo=True):
        """12-26: background POST (sweep) through the RateGate's background lane, transient errors retried with
        backoff 1, 2, 4 .. 30 s. Raises after the last try."""
        wait = 1.0
        for i in range(tries):
            if self.gate is not None:
                self.gate.take(hi=not lo)
            try:
                r = self.http.post(url, payload)
                err = r.get("error") if isinstance(r, dict) else None
                if err and rpc_transient(RuntimeError(str(err))):
                    raise RuntimeError("rpc error %s" % (err,))
                return r
            except Exception as e:      # noqa: BLE001
                if i == tries - 1 or not rpc_transient(e):
                    raise
                self.sleep(wait)
                wait = min(wait * 2, 30.0)

    def trade_open(self):
        return self.busy.locked() or bool(self._crew_open())

    def setup(self, modes=("complete", "race"), complete_max_sol=0.5, complete_slip_bps=500, hold_s=300.0,
              reserve_sol=0.01, cu_complete=600_000, cu_crank=450_000, alt=None, pump_g=None, amm_reserved=(),
              split=False, cu_buy=200_000, cu_curve=200_000, min_curve_sol=0.0):
        self.min_curve_sol = min_curve_sol
        self.sim_standin = _env("GRAD_SIM_STANDIN", 1, int) == 1
        self.sim_fork = _env("GRAD_SIM_FORK", 1, int) == 1     # dry complete: curve tx then crank tx on a local fork
        self.sim_joint = _env("GRAD_SIM_JOINT", 1, int) == 1   # dry complete: curve buy + MigrateV2 in ONE sim   # dry complete sims on a funded stand-in payer
        self._sp_cache = None
        self.modes, self.complete_max_sol, self.complete_slip_bps = tuple(modes), complete_max_sol, complete_slip_bps
        self.hold_s, self.reserve_sol, self.cu_complete, self.cu_crank = hold_s, reserve_sol, cu_complete, cu_crank
        self.alt, self.pump_g, self.amm_reserved = alt, pump_g, list(amm_reserved or [])
        # 12-17: split = Jito bundle (race 2 txs, complete 3 txs); one tx overflowed the 64-entry instruction trace
        self.split, self.cu_buy, self.cu_curve = bool(split), cu_buy, cu_curve
        self.curves: dict[str, dict] = {}
        self.fired: dict[tuple, float] = {}
        self.busy = threading.Lock()
        self._bal_epoch = 0              # bumped at every trade start / end (check_transfer)
        # 12-17 shred trigger state: last WS view per curve, shred-fired curves, WS-lag rows written, counters
        self.cstate: dict[str, tuple] = {}
        self.shred_fired: dict[str, dict] = {}
        self.shred_buys: dict[str, int] = {}
        self.lag_done: set = set()
        self.sn = {"recv": 0, "cb": 0, "cb_watched": 0, "covers": 0, "mig": 0, "bad": 0}
        self.prep_q: queue.Queue = queue.Queue()
        self.prep_pending: set = set()
        self.prep_sol, self.touch_race_sol = PREP_SOL, TOUCH_RACE_SOL
        self.complete_pool_buy = False     # 12-17 Jerome: complete mode spends the budget on the curve, no pool buy
        self.recent_cb: dict[str, tuple] = {}     # unwatched curve -> (t, last shred buy msg), RECENT_S
        self.touches: dict[str, list] = {}       # watched curve -> CPI touches seen (last 5)
        self._w_last = None
        self.first_seen: dict[str, int] = {}
        # 12-26 ~06:20 tokens bought on each curve so far (sum of real_token drops between WS pushes, in tokens):
        # balance reads keep the mark at their start, so the gate can add what was bought since an older read
        self.cum_buy: dict[str, float] = {}
        self.last_tok: dict[str, int] = {}
        self.migs: dict[str, dict] = {}          # curve -> first migration seen in shreds (ride mode)
        self.ride_watch_s = RIDE_WATCH_S
        self.ride_wait_s, self.ride_sell_max_s, self.ride_crank_max_s = RIDE_WAIT_S, RIDE_SELL_MAX_S, RIDE_CRANK_MAX_S
        self.ride_hold_s = RIDE_HOLD_S
        self.ride_tp_pct, self.ride_tp_poll_s = RIDE_TP_PCT, RIDE_TP_POLL_S
        self.ride_sl_pct = RIDE_SL_PCT
        self.ride_trail_pct = RIDE_TRAIL_PCT
        self.trail_arm_pct = TRAIL_ARM_PCT
        self.ride_bag_check_s = RIDE_BAG_CHECK_S
        self.ride_blind_s = RIDE_BLIND_S
        self.staked_resend_gap_s = 0.0
        self.shred_slot_hi = 0           # 12-19 highest slot in any forwarded shred message (measures RPC read lag)
        self.ride_bag_wait_s = RIDE_BAG_WAIT_S
        self.bag_left_wait_s = 8.0       # GRAD_BAG_LEFT_WAIT_S (12-23): re-read a bag left after the sell loop
        self.ride_min_sol = RIDE_MIN_SOL
        self.ride_fire = True            # 12-21 GRAD_RIDE_FIRE=0: ride triggers logged + skipped, tester stays armed
        self.ride_headroom_pct = 0.0     # GRAD_RIDE_HEADROOM_PCT (env default RIDE_HEADROOM_PCT)
        self.ride_shred = False          # GRAD_RIDE_SHRED (env default RIDE_SHRED)
        self.ride_shred_cap = False      # GRAD_RIDE_SHRED_CAP: shred ride buys ask the cap's worth (shred_cap_ask)
        self.ride_shred_ws = False       # GRAD_RIDE_SHRED_WS: shred signal, buy the whole LAST WS remainder (12-20)
        self.ride_shred_over_sol = 0.5   # GRAD_RIDE_SHRED_OVER_SOL: WS remainder may be at most cap + this
        self.shred_off = set()           # curves where a cap-sized shred buy bailed: WS fires only
        # 12-21 Jerome post mortem (3 WS-only losses to 38nrHYJx after the shred re-arm): GRAD_RIDE_SHRED_CHAIN 1 =
        # shred buys in the SAME slot, newer than the last WS state, are chained (a curve crossed by 2-3 small buys in
        # one slot never fired: each was predicted alone on the WS state). Never across slots (12-17 chaining bug).
        self.ride_shred_chain = True
        self.slot_pred: dict[str, tuple] = {}    # curve -> (shred slot, curve predicted after that slot's buys)
        self.seen_sol = 2.0              # GRAD_SHRED_SEEN_SOL: log every shred buy / touch at <= cap + this SOL left
        self.ride_open_wait_s = 0.0      # GRAD_RIDE_OPEN_WAIT_S: our buy left the curve open -> wait for completion
        self.ride_fast_bail = 1          # GRAD_RIDE_FAST_BAIL (12-23): decide + sell back from one read at our landing slot
        self.ride_fast_read_s = RIDE_FAST_READ_S
        self.rts = None                  # 12-19 grad_rts.Tracker (ride mode): live round_trip_share per curve
        self.ride_max_rts = 0.0          # GRAD_RIDE_MAX_RTS: 0 = log only; > 0 = skip ride fires with rts above it
        self.rts_start_sol = 99.0         # GRAD_RTS_START_SOL: history load starts at <= this many SOL left
        self.ride_max_top1 = 0.0         # GRAD_RIDE_MAX_TOP1 (12-23): 0 = off; 0.30 = skip when the top wallet holds > 30%
        self.ride_max_top10 = 0.0        # GRAD_RIDE_MAX_TOP10 (12-20): 0 = log only; e.g. 0.5 = skip when top 10 wallets hold >= 50%
        self.rts_unknown = "skip"        # GRAD_RIDE_RTS_UNKNOWN: gate on and rts not ready -> skip | fire
        self.holders = None              # 12-26 grad_rts.Holders: top-20-holder check for capped curves
        self.holders_mode = "off"        # GRAD_HOLDERS: off | log (fields + would-be verdict only) | live (gates capped curves)
        self.sweep_max, self.sweep_max_curve_sol, self.sweep_last = SWEEP_MAX, MAX_CURVE_SOL, None
        self.sweep_max_pages = 20000             # GRAD_SWEEP_MAX_PAGES safety cap per scan
        # 12-21 crew tester (GRAD_CREW*): shred curve buys per slot -> crew check on each shred migration
        self.crew_on, self.crew_fire, self.crew_paper = False, False, True
        self.crew_sol, self.crew_max_trades, self.crew_max_loss_sol = CREW_SOL, 10, 1.0
        self.crew_rule, self.crew_min_buyers, self.crew_min_buy_sol = "bundled", 3, 2.0
        # 12-21 bundled1 (gradfilter d29dd5bf): every BUNDLED migration (curve buy in the migration slot), gated
        # rts <= 0.35 / top10 < 0.5, skip a >= 5 SOL pool buy in the migration slot, enter the next slot
        self.crew_max_rts, self.crew_max_top10, self.crew_big_sol, self.crew_max_lag = 0.35, 0.5, 5.0, 2
        self.crew_read_wait_s, self.crew_read_step_s = 2.0, 0.05   # pool read retries (12-21 empty-vault fix)
        # 12-21 Jerome 'as soon as we see the migration we should be able to fire': GRAD_CREW_SHRED_FIRE 1 = no RPC
        # pool read; the buy is priced on the known opening pool (seed reserves) and min_out is set so a pool
        # buy of >= GRAD_CREW_BIG_SOL landed ahead of ours makes our tx fail (fee only) = the big-buy skip on chain
        self.crew_shred_fire = False
        self.crew_wallets = tuple(w for w in CREW_WALLETS.split(",") if w)
        self.crew_slip_bps = 3000
        self.crew_hold_s, self.crew_sl_pct, self.crew_trail_pct, self.crew_tp_pct = 300.0, 0.0, 0.0, 0.0
        self.crew_sl_delay_s = 2.0
        self.crew_max_top1 = 0.0          # GRAD_CREW_MAX_TOP1 (12-26): 0 = off; 0.10 = skip when the top wallet holds > 10%
        # 01-02 Jerome ('if the coin is within 10% of our filters, flip a coin to decide if we go'): GRAD_CREW_FLIP_PCT
        # = margin in % of each cut (0 = off), GRAD_CREW_FLIP_ODDS = chance of yes (0.5); a flip on every decision
        self.crew_flip_pct, self.crew_flip_odds = 0.0, 0.5
        self.crew_flips: dict = {}
        self.rng = random.Random()
        # 01-02 Jerome ('absolutely, go again'): a flip 'no' on an attempt that did not create the pool frees the coin,
        # so the real migration is checked again and flipped again (GRAD_CREW_FLIP_REARM per coin, 0 = off)
        self.crew_flip_pend: dict = {}
        self.crew_flip_rearms: dict = {}
        self.crew_flip_rearm = 3
        self.crew_flip_check_s = CREW_FLIP_CHECK_S
        self.crew_hold_age_s = CREW_HOLD_AGE_S   # GRAD_CREW_HOLD_AGE_S
        self.crew_hist_fallback = False   # GRAD_CREW_HIST_FALLBACK: no balance read before the migration -> history figures
        self.crew_poll_s = CREW_POLL_S    # GRAD_CREW_POLL_S
        # 12-21 Jerome: the tester has its OWN lock ('if we fire at a bundle and it migrates, we may miss the
        # opportunity to hit the migration'): a tester bag never blocks a ride fire, a ride bag never blocks the
        # tester. The tester books its P&L from its own txs (crew ledger); ride trades take those out of their
        # wallet difference; the tester skips unless the wallet keeps the ride's full-cap need after its buy.
        self.crew_busy = CrewSlots(1)     # 01-01: GRAD_CREW_MAX_OPEN slots (set_crew_max_open)
        self.crew_max_open = 1
        self._lw_lock, self._lw_n, self._lw_saved = threading.Lock(), 0, None
        self.crew_bags: dict = {}         # mint -> open time: never two tester bags on one coin
        self._crew_cnt = threading.Lock() # trade / loss counters and slot bookings across tester threads
        self._crew_reserved = 0           # slots taken whose trade is not counted in crew_trades yet
        self._crew_pend_lam = 0           # tester buys booked in a slot and not yet in _last_bal (wallet check)
        self.crew_ride_reserve = True     # GRAD_CREW_RIDE_RESERVE
        self._ledger = threading.Lock()
        self._crew_flow = 0               # lamports moved by booked crew txs since start (+ in, - out)
        self._crew_inflight = 0           # crew txs sent and not booked yet
        self._crew_seq = 0                # bumped at every crew send / booking
        self.crew_trades, self.crew_net_sol = 0, 0.0
        self.slot_cb: dict[int, list] = {}
        self.crew_done: set = set()
        self.crew_rearms: dict = {}
        self.crew_rearm = 3
        # 01-01 wait rule: curve -> completion seen {slot, how, t}; curve -> waiting attempts {first, last, n, t0}
        self.crew_comp: dict = {}
        self.crew_wait: dict = {}
        self.crew_pred: dict = {}
        self.crew_wait_on = True
        self.crew_wait_s = CREW_WAIT_S
        return self

    # websocket thread: queue only (+ remember the curve's state for the shred trigger, queue a prep-ahead)
    def on_curve(self, slot, curve, raw):
        t = self.clock()
        c = gc.parse_curve(raw)
        if c:
            self.first_seen.setdefault(curve, slot)
            old = self.cstate.get(curve)
            if old is None or slot >= old[0]:   # an out-of-order (older) push never replaces a newer one
                self.cstate[curve] = (slot, c, t, raw)
                Arm._count_buys(self, curve, c)
                if c["complete"] and curve in getattr(self, "crew_wait", {}):
                    # 01-01 wait rule: a bundle attempt is waiting on this curve; the main loop decides
                    self.q.put((t, {"shred": {"k": "crew_ws_complete", "curve": curve, "s": slot}}))
            rem = gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9 if not c["complete"] else 0.0
            if (self.rts is not None and not c["complete"] and rem <= self.rts_start_sol
                    and c["real_quote"] / 1e9 + rem >= self.min_curve_sol):
                self.rts.watch(curve, rem)      # 12-19: page the curve's whole history in the background
                if self.holders is not None:
                    self.holders.want(curve, rem)   # 12-26: capped (or compare) curves -> top-20-holder check
            if (not c["complete"] and curve not in self.curves and curve not in self.prep_pending
                    and rem <= self.prep_sol and c["real_quote"] / 1e9 + rem >= self.min_curve_sol):
                self.prep_pending.add(curve)
                self.prep_q.put((curve, raw))
        self.q.put((t, {"slot": slot, "curve": curve, "raw": raw}))

    def _count_buys(self, curve, c):
        """12-26 ~06:20: add the curve's real_token drop since the previous push to cum_buy (tokens, 6 decimals).
        Net per push, so a buy and a sell between two pushes partly cancel (a slight undercount)."""
        cb = getattr(self, "cum_buy", None)
        if cb is None:
            return
        rt = int(c.get("real_token") or 0)
        prev = self.last_tok.get(curve)
        self.last_tok[curve] = rt
        if prev is not None and rt < prev:
            cb[curve] = cb.get(curve, 0.0) + (prev - rt) / 1e6
        else:
            cb.setdefault(curve, 0.0)

    def _mark(self, curve):
        return (getattr(self, "cum_buy", None) or {}).get(curve, 0.0)

    # -- 12-19 sweep: curves idle inside the window (never pushed) ---------------------------------------------
    def seed_curve(self, slot, curve, raw, t=None, rts_sol=None):
        """One swept curve: -> 'new' (first time in cstate) | 'refresh' | a skip reason. Never queues a decide."""
        t = self.clock() if t is None else t
        c = gc.parse_curve(raw)
        if not c:
            return "unparsed"
        if c["complete"]:
            return "complete"
        if c["real_token"] <= 0:
            return "empty"
        if c.get("quote_mint", gc.WSOL) != gc.WSOL:
            return "quote not SOL"
        rem = gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9
        total = c["real_quote"] / 1e9 + rem
        if total < self.min_curve_sol:
            return "small"
        if total > self.sweep_max_curve_sol:
            return "non-standard"
        old = self.cstate.get(curve)
        if old is None or (slot or 0) >= (old[0] or 0):
            self.cstate[curve] = (slot, c, t, raw)
        else:            # a newer WS push is already held: keep it, only mark the curve as still in the window
            self.cstate[curve] = (old[0], old[1], t, old[3])
            c = old[1]
            if c["complete"]:
                return "refresh"
            rem = gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9
        self.first_seen.setdefault(curve, slot)
        rts_sol = self.rts_start_sol if rts_sol is None else rts_sol
        if self.rts is not None and rem <= rts_sol:
            self.rts.watch(curve, rem)
            if self.holders is not None:
                self.holders.want(curve, rem)
        if (curve not in self.curves and curve not in self.prep_pending and rem <= self.prep_sol):
            self.prep_pending.add(curve)
            self.prep_q.put((curve, raw))
        return "new" if old is None else "refresh"

    def sweep_once(self, nb, post=None, url=None, rts_sol=None):
        """ONE paged getProgramAccountsV2 scan of open curves with real_token < 2^48 raw (bytes 30-31 zero, complete
        byte 48 zero, first 115 bytes), kept locally if byte29 < nb (the WS window). -> stats dict.
        12-19 ~13:20: the first version ran 24 scans (one per byte29) capped at 50 pages each; Helius pages over its
        index and returns few or no accounts per page until paginationKey is null, so every scan stopped at the cap
        (1,200 calls, 1 curve found). Now one scan to the end (GRAD_SWEEP_MAX_PAGES safety cap, default 20000);
        after a scan that reached the end, later sweeps ask changedSinceSlot = that scan's slot - 300 only."""
        pace = 1.0 / self.sweep_rps if getattr(self, "sweep_rps", 0) and post is None else 0.0
        post = post or self.post_retry      # 12-26: gated + retried (was self.http.post: unpaced, one 429 ended it)
        url = url or self.rpc_url
        t0 = self.clock()
        t_last = None
        filt = [{"memcmp": {"offset": 0, "bytes": cp.b58encode(gcv.CURVE_DISC)}},
                {"memcmp": {"offset": 30, "bytes": cp.b58encode(bytes([0, 0]))}},
                {"memcmp": {"offset": 48, "bytes": cp.b58encode(bytes([0]))}}]
        since = getattr(self, "sweep_since", None)
        got, calls, errors, scanned, pkey, done, slot0 = [], 0, 0, 0, None, False, None
        while True:
            cfg = {"encoding": "base64", "filters": filt, "withContext": True, "commitment": "processed",
                   "limit": 10000, "dataSlice": {"offset": 0, "length": 115}}
            if since:
                cfg["changedSinceSlot"] = int(since)
            if pkey:
                cfg["paginationKey"] = pkey
            calls += 1
            if pace and t_last is not None:
                self.sleep(max(0.0, pace - (self.clock() - t_last)))
            t_last = self.clock()
            try:
                r = post(url, {"jsonrpc": "2.0", "id": 1, "method": "getProgramAccountsV2", "params": [gc.PUMP, cfg]})
            except Exception as e:     # noqa: BLE001
                errors += 1
                self.log("[garm] sweep page %d failed: %r" % (calls, e))
                break
            if not isinstance(r, dict) or "error" in r:
                errors += 1
                self.log("[garm] sweep page %d error: %s" % (
                    calls, str(r.get("error") if isinstance(r, dict) else r)[:200]))
                break
            res = r.get("result") or {}
            slot = (res.get("context") or {}).get("slot")
            if slot0 is None:
                slot0 = slot
            val = res.get("value") if "value" in res else res
            for a in (val or {}).get("accounts") or []:
                try:
                    d = a["account"]["data"]
                    raw = base64.b64decode(d[0] if isinstance(d, list) else d)
                except (KeyError, TypeError, ValueError):
                    continue
                scanned += 1
                if len(raw) > 31 and raw[29] < int(nb) and raw[30] == 0 and raw[31] == 0:
                    got.append((slot, a["pubkey"], raw))
            pkey = (val or {}).get("paginationKey")
            if not pkey:
                done = True
                break
            if calls >= self.sweep_max_pages:
                break
        if done and slot0:
            self.sweep_since = max(0, int(slot0) - 300)

        def rem_of(raw):
            c = gc.parse_curve(raw)
            if not c or c["complete"] or c["real_token"] <= 0:
                return 1e9
            return gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9
        got.sort(key=lambda g: rem_of(g[2]))
        st = Counter()
        t = self.clock()
        for n, (slot, curve, raw) in enumerate(got):
            if n >= self.sweep_max:
                st["over GRAD_SWEEP_MAX"] += 1
                continue
            st[self.seed_curve(slot, curve, raw, t=t, rts_sol=rts_sol)] += 1
        out = {"in_window": len(got), "calls": calls, "errors": errors, "s": round(self.clock() - t0, 1),
               "scanned": scanned, "reached_end": done, "since": since}
        out.update(st)
        return out

    def check_transfer(self, min_sol=TRANSFER_MIN_SOL):
        """12-20 (25WKKkk7 showed +2.9985 SOL net with no bag = Jerome's ~3 SOL wallet top-up): bal0 of a trade was
        the balance after the PREVIOUS trade, so SOL moved in or out between trades landed in the next trade's
        true_net_sol and moved the MAX_LOSS_SOL base. Read the wallet while no trade is open; a change of >= min_sol
        is a transfer: row garm_transfer, start_bal shifted by the same amount (loss cap counts trading only),
        _last_bal refreshed. Smaller changes only refresh _last_bal (late fees stay in the loss count). Returns the
        delta in lamports applied as a transfer, else 0. Never takes the trade lock (a fire is never blocked)."""
        if not self.fire or self.busy.locked() or self._last_bal is None or self._crew_open():
            return 0
        ep, cs = self._bal_epoch, self._crew_seq
        bal = self.balance()
        if self.busy.locked() or self._crew_open() or ep != self._bal_epoch or cs != self._crew_seq or bal is None:
            return 0          # a trade started or ended during the read: try again next time
        d = int(bal) - int(self._last_bal)
        if d == 0:
            return 0
        if abs(d) < min_sol * 1e9:
            self._last_bal = int(bal)
            return 0
        self.start_bal = int(self.start_bal or 0) + d
        self.write({"kind": "garm_transfer", "t": round(time.time(), 3), "delta_sol": round(d / 1e9, 6),
                    "bal_before": self._last_bal, "bal_after": int(bal), "start_bal": self.start_bal})
        self.log("[garm] TRANSFER %+.4f SOL into the sniper wallet (not trading P&L; loss cap base moved)" % (d / 1e9))
        self._last_bal = int(bal)
        return d

    @rpc_lo
    def flag_loop(self, stop=None, every=0.5):  # pragma: no cover - box I/O
        """12-26: grad-trade-open.json = {open, t} every 0.5 s; gradlive reads it and slows its reads while open."""
        path = getattr(self, "trade_flag", None) or os.path.join(HERE, TRADE_FLAG)
        while not (stop and stop.is_set()):
            try:
                self.write_trade_flag(path)
            except OSError:
                pass
            time.sleep(every)

    def write_trade_flag(self, path):
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"open": bool(self.trade_open()), "t": round(time.time(), 2),
                       "crew_open": getattr(getattr(self, "crew_busy", None), "open", 0)}, fh)
        os.replace(tmp, path)

    def rpc_minute(self, prev):
        """12-26: one row of request counts since `prev` (a dict this returns): gate hi / lo, HTTP status counts of
        every request this process made, history calls / errors by kind. Written to grad-rpc-min.jsonl a minute."""
        now = time.time()
        g = self.gate
        cur = {"t": now, "hi": g.taken["hi"] if g else None, "lo": g.taken["lo"] if g else None,
               "http": dict(cp.Http.stats), "rts_calls": self.rts.calls if self.rts else 0,
               "rts_errors": self.rts.errors if self.rts else 0,
               "rts_kinds": dict(self.rts.err_kinds) if self.rts else {},
               "rts_meth": dict(getattr(self.rts, "err_methods", {}) or {}) if self.rts else {},
               "rts_credits": self.rts.credits if self.rts else 0}
        row = None
        if prev:
            dt = max(1e-6, now - prev["t"])
            d = lambda a, b: {k: v - (b or {}).get(k, 0) for k, v in (a or {}).items() if v - (b or {}).get(k, 0)}  # noqa: E731
            http = d(cur["http"], prev["http"])
            n = sum(v for k, v in http.items() if k not in ("conn_err", "conn_stale"))
            row = {"kind": "garm_rpc_min", "proc": "grad_arm", "t": round(now, 1), "secs": round(dt, 1),
                   "requests": n, "rps": round(n / dt, 2), "http": {str(k): v for k, v in http.items()},
                   "gate_hi": (cur["hi"] - prev["hi"]) if g and prev["hi"] is not None else None,
                   "gate_lo": (cur["lo"] - prev["lo"]) if g and prev["lo"] is not None else None,
                   "rts_calls": cur["rts_calls"] - prev["rts_calls"], "rts_errors": cur["rts_errors"] - prev["rts_errors"],
                   "rts_err_kinds": d(cur["rts_kinds"], prev["rts_kinds"]),
                   "rts_err_methods": d(cur.get("rts_meth"), prev.get("rts_meth")),
                   "rts_credits": cur["rts_credits"] - prev["rts_credits"],
                   "rts_state": self.rts.stats() if self.rts else {}, "trade_open": bool(self.trade_open())}
        return cur, row

    def transfer_loop(self, every=TRANSFER_S, stop=None):  # pragma: no cover - box I/O
        while not (stop and stop.is_set()):
            time.sleep(every)
            try:
                self.check_transfer()
            except Exception as e:      # noqa: BLE001
                self.log("[garm] transfer check failed: %r" % (e,))

    @rpc_lo
    def sweep_loop(self, nb, every, stop=None, rts_sol=None):  # pragma: no cover - box I/O
        first = True
        while stop is None or not stop.is_set():
            try:
                r = self.sweep_once(nb, rts_sol=rts_sol)
                self.sweep_last = r
                self.log("[garm] sweep%s: %d curves in window | seeded new %d (idle, never pushed) refreshed %d | "
                         "skipped %s | %d calls %d errors %.1f s | open curves read %d | scan %s%s" % (
                             " (start)" if first else "", r["in_window"], r.get("new", 0), r.get("refresh", 0),
                             ", ".join("%s %d" % (k, v) for k, v in sorted(r.items())
                                       if k not in ("in_window", "calls", "errors", "s", "new", "refresh", "scanned",
                                                    "reached_end", "since")) or "none",
                             r["calls"], r["errors"], r["s"], r.get("scanned", 0),
                             "complete" if r.get("reached_end") else "CUT at GRAD_SWEEP_MAX_PAGES / error",
                             " (changed since slot %s)" % r["since"] if r.get("since") else " (full)"))
            except Exception as e:     # noqa: BLE001
                self.log("[garm] sweep failed: %r" % (e,))
            first = False
            if not every or every <= 0:     # 12-19 ~13:30: start-only sweep (a full scan ~3,500 pages)
                return
            t_end = time.time() + every
            while time.time() < t_end and not (stop and stop.is_set()):
                time.sleep(1.0)

    # -- shred trigger ------------------------------------------------------------------------------------------
    def prep_worker(self, stop=None):
        """Prep curves on their first WS push (mint, MigrateV2 accounts, pool state) so a shred trigger signs at once."""
        while stop is None or not stop.is_set():
            try:
                curve, raw = self.prep_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if curve not in self.curves:
                    self._prep(curve, raw)
            except Exception as e:   # noqa: BLE001
                self.log("[garm] prep-ahead %s failed: %r" % (curve[:8], e))
            finally:
                self.prep_pending.discard(curve)

    def on_shred_msg(self, data, t=None):
        """UDP thread: parse one forwarded message, queue it only if it concerns a watched curve."""
        t = self.clock() if t is None else t
        self.sn["recv"] += 1
        try:
            m = json.loads(data)
        except (ValueError, TypeError):
            self.sn["bad"] += 1
            return
        s_ = m.get("s")
        if isinstance(s_, int) and s_ > self.shred_slot_hi:
            self.shred_slot_hi = s_
        if m.get("k") == "cb":
            self.sn["cb"] += 1
            if self.crew_on and isinstance(s_, int):
                self._crew_note_buy(s_, m)
            if m.get("curve") not in self.cstate:
                self.recent_cb[m.get("curve")] = (t, m)
                if len(self.recent_cb) > 20_000:
                    cut = t - RECENT_S
                    self.recent_cb = {k: v for k, v in self.recent_cb.items() if v[0] >= cut}
                return
            self.sn["cb_watched"] += 1
        elif m.get("k") == "touch":
            self.sn["touch"] = self.sn.get("touch", 0) + 1
            if self.crew_on and isinstance(s_, int):
                self._crew_note_buy(s_, m)
            if m.get("curve") not in self.cstate:
                return
            self.sn["touch_watched"] = self.sn.get("touch_watched", 0) + 1
        elif m.get("k") == "mig":
            self.sn["mig"] += 1
            try:
                m["curve"] = curve_of(m["mint"])
            except Exception:    # noqa: BLE001
                return
            if m["curve"] not in self.cstate and not self.crew_on:
                return
        else:
            return
        self.q.put((t, {"shred": m}))

    def shred_listener(self, port, stop=None):  # pragma: no cover - socket I/O
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        s.bind(("127.0.0.1", port))
        s.settimeout(0.5)
        self.log("[garm] shred trigger listening on 127.0.0.1:%d (needs the dip runner with --grad 1 and the "
                 "curve-buy forward)" % port)
        while stop is None or not stop.is_set():
            try:
                data, _ = s.recvfrom(65536)
            except socket.timeout:
                continue
            self.on_shred_msg(data)

    def _on_shred(self, m, t_q):
        t0 = self.clock()
        curve = m["curve"]
        if m["k"] == "crew_ws_complete":
            return self._crew_comp_seen(curve, m.get("s"), "ws push complete", t_q or t0)
        if m["k"] == "mig":
            # 01-01: grad_watch now forwards every repeat attempt inside its window too (r 1); a repeat on a curve
            # nobody waits on only updates the newest migration (no row), so the flood stays cheap
            quiet = bool(m.get("r")) and curve not in self.crew_wait
            if curve in self.cstate:
                # 12-26 (Ax5DHMF6: a failed migrate attempt at 22:16, curve still 3.485 SOL from complete at 22:20):
                # shreds forward FAILED attempts too, and grad_watch forwards again once its 5-slot window closes, so
                # a later message (the real migration) replaces an older one; _ride_wait ignores one seen before our
                # buy landed.
                old_m = self.migs.get(curve)
                new_m = {"t": t_q or t0, "slot": m.get("s"), "pos": m.get("n"), "payer": m.get("p"),
                         "ms": m.get("ms"), "by": "shred"}
                if old_m is None or (new_m["slot"] or 0) > (old_m.get("slot") or 0) or (
                        not new_m["slot"] and new_m["t"] > old_m["t"]):
                    self.migs[curve] = new_m
            if self.crew_on:
                try:
                    self._crew_check(m, t_q or t0)
                except Exception as e:  # noqa: BLE001
                    self.write({"kind": "garm_crew", "mode": "crew", "curve": curve, "mint": m.get("mint"),
                                "slot": m.get("s"), "error": repr(e)[:300]})
            if curve in self.cstate and not quiet:
                sf = self.shred_fired.get(curve)
                self.write({"kind": "garm_shred_mig", "curve": curve, "mint": m.get("mint"), "pool": m.get("pool"),
                            "slot": m.get("s"), "pos": m.get("n"), "ms": m.get("ms"), "payer": m.get("p"),
                            "t": round(t_q or t0, 3), "we_fired": bool(sf),
                            "slots_after_our_trigger": (m.get("s") - sf["shred_slot"]) if sf and m.get("s") else None,
                            "ms_after_our_trigger": round(1000 * ((t_q or t0) - sf["t"]), 1) if sf else None,
                            "repeat": bool(m.get("r"))})
            return
        st = self.cstate.get(curve)
        if st is None:
            return
        if m["k"] == "touch":
            return self._on_touch(m, st, t0, t_q)
        self.shred_buys[curve] = self.shred_buys.get(curve, 0) + 1
        c = st[1]
        if self.crew_on and m["k"] == "cb" and self.crew_wait_on:
            try:
                self._crew_comp_note(curve, st, m, t_q or t0)
            except Exception as e:  # noqa: BLE001
                self.write({"kind": "garm_crew_wait", "curve": curve, "slot": m.get("s"), "error": repr(e)[:300]})
        if c["complete"]:
            return
        base, chained = c, False
        s_ = m.get("s")
        chain_on = self.ride_shred_chain and "ride" in self.modes
        if chain_on and isinstance(s_, int) and isinstance(st[0], int) and s_ > st[0]:
            sp = self.slot_pred.get(curve)
            if sp and sp[0] == s_ and sp[1].get("_ws_slot") == st[0]:
                base, chained = sp[1], True
        seen = self._seen_row(curve, c, m, t_q, "cb")
        if seen is not None:
            seen["chained"] = chained
        cost = gc.complete_cost(c, CURVE_FEE_BPS)
        if m["kind"] == "tok":
            covers = m["a0"] >= c["real_token"] and m["a1"] >= cost["lamports"]
        else:
            covers = m["a0"] >= cost["with_fee"]
        if not covers:
            # 12-17 (slotpos: the completing buy sat at block idx 228, the migration at 229 = one bundle, so the
            # race is likely lost before it starts): predict the curve after this buy and fire COMPLETE from shreds
            # as soon as the rest costs <= GRAD_COMPLETE_MAX_SOL, without waiting for the WS push.
            c_new = predict_after_buy(base, m["kind"], m["a0"])
            if chain_on and isinstance(s_, int) and isinstance(st[0], int) and s_ > st[0]:
                self.slot_pred[curve] = (s_, dict(c_new, _ws_slot=st[0]))
            c_new.pop("_ws_slot", None)
            if seen is not None:
                seen["rem_after"] = round(gc.complete_cost(c_new, CURVE_FEE_BPS)["with_fee"] / 1e9, 4)
                if chained:
                    seen["rem_base"] = round(gc.complete_cost(base, CURVE_FEE_BPS)["with_fee"] / 1e9, 4)
            # ask for the PRE-buy remainder (partial_fill buys whatever is left) but cap the SOL at the predicted
            # post-buy cost + slip: if that buy didn't land before ours, ours costs more than the cap and fails.
            # 12-17 box: 2 of 2 shred completes sim 6002 TooMuchSolRequired with the node's curve 5.5-25 SOL from
            # completion vs our 0.14-0.25 SOL prediction: chained predictions subtracted every forwarded buy, incl.
            # failed / never-landed ones (shreds carry them) and ignored sells. Now each buy is predicted on the last
            # WS state ONLY (cstate is never overwritten by a prediction), so one buy must take the curve to the line.
            c_new["req_token"] = c["real_token"]
            mode = decide(c_new, self.fired, self.modes, self.complete_max_sol, curve, self.min_curve_sol)
            if seen is not None:
                seen["out"] = mode or ("fired key held" if any(k[0] == curve for k in self.fired) else "no mode")
                self.write(seen)
            if mode not in ("complete", "ride"):
                return
            if mode == "ride" and curve in self.shred_off:
                self.sn["ride_shred_off"] = self.sn.get("ride_shred_off", 0) + 1
                return
            if mode == "ride" and self.ride_shred_ws:
                # 12-20 Jerome after diag1 (8 of 10 no-bags lost to 38nrHYJx, which reacts INSIDE the slot to the
                # same small buy that takes the curve under the cap; our WS push comes after that slot executed):
                # shreds give the signal, the LAST WS state the price. Ask the whole WS remainder (+headroom) priced
                # on that state: if the shred buy landed first, partial_fill takes only what is left (< cap); if it
                # didn't, we buy the WS remainder ourselves and still complete. Guard: WS remainder <= cap + OVER
                # (the 5 old shred 6002s had 4.9-5.9 SOL left on the WS state).
                ws_rem = gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9
                if ws_rem > self.complete_max_sol + self.ride_shred_over_sol:
                    self.sn["ride_shred_ws_over"] = self.sn.get("ride_shred_ws_over", 0) + 1
                    return
                amt, mx, _ = ride_ask(c, self.ride_headroom_pct, self.complete_slip_bps)
                c_new["cap_ask"] = (max(int(amt), int(c["real_token"])), mx)
                c_new["ws_ask"] = True
                return self._shred_fire(mode, c_new, st, m, t0, t_q)
            if mode == "ride" and self.ride_shred_cap:
                c_new["cap_ask"] = shred_cap_ask(c, c_new, self.complete_max_sol, self.ride_headroom_pct,
                                                 self.complete_slip_bps)
            if mode == "ride" and not self.ride_shred:
                # Jerome 12-17: ride doesn't race to complete, so its buy fires on the WS curve state only (shred
                # fires on a predicted buy gave 6002 when that buy hadn't landed first); shreds still drive the sell.
                # 12-20 Jerome (no-bag misses: rivals complete in the push slot): GRAD_RIDE_SHRED 1 fires from shreds
                self.sn["ride_shred_skip"] = self.sn.get("ride_shred_skip", 0) + 1
                return
            return self._shred_fire(mode, c_new, st, m, t0, t_q)
        if seen is not None:
            seen["out"] = "covers (race path)"
            self.write(seen)
        self.sn["covers"] += 1
        c_pred = dict(c, complete=True, real_token=0, real_quote=c["real_quote"] + cost["lamports"])
        if decide(c_pred, self.fired, self.modes, self.complete_max_sol, curve, self.min_curve_sol) != "race":
            return
        return self._shred_fire("race", c_pred, st, m, t0, t_q)

    def _seen_row(self, curve, c, m, t_q, k):
        """12-21: one row per forwarded shred buy / CPI touch on a watched curve with <= cap + GRAD_SHRED_SEEN_SOL
        left (WS state): which txs reached us and what the shred path decided (why a WS-only loss got no shred fire)."""
        if self.seen_sol <= 0 or "ride" not in self.modes:
            return None
        rem = gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9
        if rem > self.complete_max_sol + self.seen_sol:
            return None
        return {"kind": "garm_shred_seen", "k": k, "curve": curve, "slot": m.get("s"), "pos": m.get("n"),
                "ms": m.get("ms"), "buyer": m.get("user") or m.get("p"), "bkind": m.get("kind"), "a0": m.get("a0"),
                "progs": m.get("progs"), "ws_slot": c and self.cstate.get(curve, (None,))[0],
                "rem_ws": round(rem, 4), "t": round(t_q or self.clock(), 3)}

    def _on_touch(self, m, st, t0, t_q):
        """A router CPI tx lists a watched curve (amount unknown): log it; fire race if little is left (speculative:
        the crank fails and the bundle never lands unless that tx completed the curve). Own fired key 'race_touch',
        so the WS race still fires as the fallback."""
        curve = m["curve"]
        lst = self.touches.setdefault(curve, [])
        lst.append({"slot": m.get("s"), "pos": m.get("n"), "ms": m.get("ms"), "payer": m.get("p"),
                    "progs": m.get("progs")})
        del lst[:-5]
        c = st[1]
        if not c["complete"]:
            seen = self._seen_row(curve, c, m, t_q, "touch")
            if seen is not None:
                self.write(seen)
        if c["complete"] or "race" not in self.modes or (curve, "race_touch") in self.fired \
                or (curve, "race") in self.fired:
            return
        rem = gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"]
        if rem / 1e9 > self.touch_race_sol or c["real_quote"] / 1e9 + rem / 1e9 < self.min_curve_sol:
            return
        c_pred = dict(c, complete=True, real_token=0, real_quote=c["real_quote"] + rem)
        return self._shred_fire("race", c_pred, st, m, t0, t_q, trigger="touch", key="race_touch")

    def _shred_fire(self, mode, c, st, m, t0, t_q, trigger="shred", key=None):
        """Fire `mode` from a shred buy. race: c = predicted completed curve (no pool_old check: the curve completes
        in that very tx). complete: c = curve predicted after the buy (rest <= GRAD_COMPLETE_MAX_SOL).
        trigger 'touch' = a router CPI tx on the curve (amount unknown), fired key `key`."""
        curve = m["curve"]
        self.fired[(curve, key or mode)] = t0
        self.shred_fired[curve] = {"t": t_q or t0, "shred_slot": m.get("s"), "mode": mode, "trigger": trigger,
                                   "key": key or mode}
        self.sn["fire_" + (key or mode)] = self.sn.get("fire_" + (key or mode), 0) + 1
        rec = {"kind": "garm", "mode": mode, "trigger": trigger, "curve": curve, "slot": m.get("s"),
               "t": round(t0, 3), "ms_queue": round(1000 * (t0 - (t_q or t0)), 1), "armed": self.fire,
               "rem_sol": round(gc.complete_cost(st[1], CURVE_FEE_BPS)["with_fee"] / 1e9, 6),
               "rem_sol_after": round(gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9, 6)
               if mode in ("complete", "ride") else 0.0, "rt": c["real_token"], "rq": c["real_quote"],
               "ws_slot": st[0], "ws_age_ms": round(1000 * (t0 - st[2]), 1), "shred_ms": m.get("ms"),
               "shred_pos": m.get("n"), "shred_buyer": m.get("user"), "shred_kind": m.get("kind"),
               "shred_amount": m.get("a0"), "shred_max": m.get("a1"), "touch_progs": m.get("progs"),
               "ms_fwd": round(1000 * ((t_q or t0) - m["w"]), 1) if m.get("w") else None}
        try:
            if t_q is not None and t0 - t_q > STALE_S:
                return self._skip(rec, "stale shred (%.1f s in queue)" % (t0 - t_q))
            info = self._info(curve, None, rec)
            if info is None:
                return
            if self._block_gate(curve, key or mode, rec, info):
                return
            if mode == "ride":
                why = self.rts_gate(curve, rec)
                if why:
                    # not fired: let the WS push (or a later shred buy) try again once rts is known
                    self.fired.pop((curve, key or mode), None)
                    self.sn["ride_shred_rts_skip"] = self.sn.get("ride_shred_rts_skip", 0) + 1
                    seen = self.__dict__.setdefault("_shred_rts_logged", set())
                    if curve in seen:       # one skip row per curve (every later shred buy would write another)
                        return None
                    seen.add(curve)
                    return self._skip(rec, why)
            self._fire(mode, c, info, rec, t0)
        except Exception as e:     # noqa: BLE001
            rec["error"] = repr(e)[:300]
            self.write(rec)

    def _release_false_fire(self, ev, c):
        """12-17 box: 3 shred fires came ~70 s (326 slots) before the real completion: the buy they fired on never
        landed (shreds carry failed / unlanded txs) and the used fired key then blocked the real completion. A WS push
        >= FALSE_FIRE_SLOTS after a shred fire that still shows the curve NOT complete = that fire was false: release
        its key so the curve can fire again (armed: only when no trade is in flight)."""
        curve = ev["curve"]
        sf = self.shred_fired.get(curve)
        if not sf or sf.get("released") or not sf.get("shred_slot") or ev["slot"] < sf["shred_slot"] + FALSE_FIRE_SLOTS:
            return
        # 12-17 box: one curve fired complete ~14 times: a complete fire only needs <= GRAD_COMPLETE_MAX_SOL left,
        # so 'still not complete 10 slots later' is normal there, not a false fire. Release race / touch keys only.
        if sf["mode"] in ("complete", "ride"):
            return
        if self.fire and self.busy.locked():
            return
        sf["released"] = ev["slot"]
        self.fired.pop((curve, sf.get("key") or sf["mode"]), None)
        self.sn["false_fire"] = self.sn.get("false_fire", 0) + 1
        self.write({"kind": "garm_false_fire", "curve": curve, "mode": sf["mode"], "trigger": sf.get("trigger"),
                    "key": sf.get("key"), "shred_slot": sf["shred_slot"], "ws_slot": ev["slot"],
                    "rem_sol": round(gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9, 6)})

    def _ws_lag(self, ev, c, t_q):
        """First WS push showing a curve complete: how long after our shred trigger (or: no shred trigger)."""
        curve = ev["curve"]
        if curve in self.lag_done or c["real_quote"] < self.min_curve_sol * 1e9:
            return
        self.lag_done.add(curve)
        sf = self.shred_fired.get(curve)
        t = t_q or self.clock()
        row = {"kind": "garm_ws_lag", "curve": curve, "mint": (self.curves.get(curve) or {}).get("mint"),
               "ws_slot": ev["slot"], "shred_fired": bool(sf), "shred_slot": sf["shred_slot"] if sf else None,
               "shred_trigger": sf.get("trigger") if sf else None,
               "ms_after_shred": round(1000 * (t - sf["t"]), 1) if sf else None,
               "shred_buys_seen": self.shred_buys.get(curve, 0), "touches": self.touches.get(curve, []),
               "first_push_slot": self.first_seen.get(curve)}
        rc = self.recent_cb.get(curve)
        if rc and t - rc[0] <= RECENT_S:     # completing buy was top-level in shreds but the curve wasn't watched yet
            m = rc[1]
            row["unwatched_cb"] = {"slot": m.get("s"), "pos": m.get("n"), "ms": m.get("ms"), "kind": m.get("kind"),
                                   "a0": m.get("a0"), "a1": m.get("a1"), "user": m.get("user"),
                                   "ms_before_push": round(1000 * (t - rc[0]), 1)}
        self.write(row)

    def write_watched(self, path=None):
        """Watched (not complete) curves for grad_watch's CPI touch forward; atomic, only when the set changed."""
        path = path or WATCH_FILE
        cut = self.clock() - 1800      # drop curves with no push or shred update for 30 min
        for k in [k for k, v in list(self.cstate.items()) if v[2] < cut]:
            self.cstate.pop(k, None)
        w = sorted(k for k, v in list(self.cstate.items()) if not v[1]["complete"])
        if w == self._w_last:
            return
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write("\n".join(w) + ("\n" if w else ""))
        os.replace(tmp, path)
        self._w_last = w

    def _info(self, curve, raw, rec):
        """Prepped info for a curve (prep inline if needed); None after writing a skip row."""
        info = self.curves.get(curve)
        if info is None or "st" not in info:
            if raw is None:
                raw = (self.cstate.get(curve) or (None, None, None, b""))[3]
            t_p = self.clock()
            info = self._prep(curve, raw)
            rec["ms_prep"] = round(1000 * (self.clock() - t_p), 1)
        rec["mint"] = info.get("mint")
        rec["mayhem"], rec["cashback"] = info.get("mayhem"), info.get("cashback")
        if "st" not in info:
            if not info.get("mint"):
                rec["mints_seen"] = info.get("mints_seen")
                self._skip(rec, "no mint maps to this curve")
            else:
                self._skip(rec, "not tradable (mint %s, quote %s)" % (info.get("mint"), info.get("quote_mint")))
            return None
        return info

    def find_mint(self, curve):
        """(mint, token program, mints seen): the curve's own mint = the one whose bonding-curve PDA IS this curve."""
        seen = []
        for prog in (gc.TOKEN, gc.TOKEN_2022):
            r = self.rpc("getTokenAccountsByOwner", [curve, {"programId": prog}, {"encoding": "jsonParsed"}]) or {}
            for v in r.get("value") or []:
                m = (((v.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info", {}).get("mint")
                if m:
                    seen.append(m)
                    if curve_of(m) == curve:
                        return m, prog, seen
        return None, None, seen

    def _prep(self, curve, raw):
        """mint + token program (curve's token account), creator, MigrateV2 accounts and pool swap state."""
        c = gc.parse_curve(raw) or {}
        info = {"curve": curve, "creator": c.get("creator"), "quote_mint": c.get("quote_mint", gc.WSOL),
                "mayhem": c.get("is_mayhem"), "cashback": c.get("is_cashback")}
        # The curve owns several token accounts (its base ATA, its WSOL quote ATA, and any ATA anyone opened for it,
        # e.g. USDC): the real mint is the one whose bonding-curve PDA IS this curve (12-17: the first account
        # returned was often the wrong mint -> MigrateV2 on another curve 6006 / curve buy 3012 in the dry run).
        m, prog, seen = self.find_mint(curve)
        if m:
            info.update(mint=m, prog=prog)
        if not info.get("mint"):
            info["mints_seen"] = seen[:6]
        if info.get("mint") and info["quote_mint"] == gc.WSOL and info["creator"]:
            info["acc"] = gc.derive(info["mint"], self.b.me, self.pump_g["withdraw_authority"], base_prog=info["prog"])
            glob = self.glob
            info["fee_recipient"] = self.pump_g["fee_recipient"]
            if info.get("mayhem"):
                # 12-17 dry run: race pool buy 6013 InvalidProtocolFeeRecipient. Mayhem-mode coins pay the RESERVED
                # fee recipients (pump Global + pump_amm GlobalConfig), not the normal ones (IDL; unverified on chain).
                if self.amm_reserved:
                    glob = dict(glob, protocol_recipients=list(self.amm_reserved))
                if self.pump_g.get("reserved_recipients"):
                    info["fee_recipient"] = cp._pick(self.pump_g["reserved_recipients"], curve)
            info["st"] = gp.state_for(gc.event_for(info["acc"]), glob, info["creator"], info["prog"],
                                      self.seed_sol_lam, self.seed_tok_raw)
        self.curves[curve] = info
        return info

    def handle(self, ev, t_q=None):
        if "shred" in ev:
            return self._on_shred(ev["shred"], t_q)
        t0 = self.clock()
        c = gc.parse_curve(ev["raw"])
        if not c:
            return
        if c["complete"]:
            self._ws_lag(ev, c, t_q)
        else:
            self._release_false_fire(ev, c)
        mode = decide(c, self.fired, self.modes, self.complete_max_sol, ev["curve"], self.min_curve_sol)
        if mode is None:
            return
        self.fired[(ev["curve"], mode)] = t0
        rec = {"kind": "garm", "mode": mode, "curve": ev["curve"], "slot": ev["slot"], "t": round(t0, 3),
               "ms_queue": round(1000 * (t0 - (t_q or t0)), 1), "armed": self.fire,
               "rem_sol": round(gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9, 6), "rt": c["real_token"],
               "rq": c["real_quote"]}
        try:
            if t_q is not None and t0 - t_q > STALE_S:
                return self._skip(rec, "stale push (%.1f s in queue)" % (t0 - t_q))
            rec["trigger"] = "ws"
            info = self._info(ev["curve"], ev["raw"], rec)
            if info is None:
                return
            if self._block_gate(ev["curve"], mode, rec, info):
                return
            if mode == "race":
                t_o = self.clock()
                old = self.pool_old(info["acc"]["pool"], ev["slot"])
                rec["ms_poolcheck"] = round(1000 * (self.clock() - t_o), 1)
                if old:
                    rec.update(old)
                    return self._skip(rec, "pool migrated long ago (tx %d slots before push)" % old["pool_age_slots"])
            if mode == "ride":
                why = self.rts_gate(ev["curve"], rec)
                if why:
                    return self._rts_skip_ws(ev["curve"], mode, rec, why)
                w = self.__dict__.get("_rts_wait", {}).pop(ev["curve"], None)
                if w:
                    rec["rts_wait_s"] = round(t0 - w["t"], 2)
                    rec["rts_wait_pushes"] = w["n"]
            self._fire(mode, c, info, rec, t0)
        except Exception as e:     # noqa: BLE001
            rec["error"] = repr(e)[:300]
            self.write(rec)

    RTS_RETRY_STATES = ("new", "hist", "error", "untracked", "tail")   # 12-26 'tail': ready, tail not caught up yet

    def _rts_skip_ws(self, curve, mode, rec, why):
        """12-20 Akame (GizwzhTj): its only WS trigger came with history 0.2 s into loading ('top10 unknown (history
        hist, chunks 0/6)'), the fired key stayed set, and the curve sat inside the cap ~18 min until a bot completed
        it without us. Now a skip because history is still LOADING (rts_state new / hist / error-with-retry /
        untracked) releases the key, so the next WS push re-runs the gate once history is ready. Capped / budget /
        rts or top10 over the cut stay final. One skip row per curve while waiting (count on the fired row as
        rts_wait_pushes / rts_wait_s). GRAD_RIDE_RTS_RETRY=0 = old behaviour."""
        if getattr(self, "rts_retry", True) and (rec.get("rts_state") in self.RTS_RETRY_STATES
                                                  or rec.get("hold_retry")) and ("unknown" in why):
            self.fired.pop((curve, mode), None)
            waits = self.__dict__.setdefault("_rts_wait", {})
            w = waits.get(curve)
            self.sn["ride_rts_wait"] = self.sn.get("ride_rts_wait", 0) + 1
            if w is not None:
                w["n"] += 1
                return None
            waits[curve] = {"t": rec.get("t") or self.clock(), "n": 1}
            rec["rts_retry"] = True
        return self._skip(rec, why)

    def _holders_rec(self, curve, rec):
        """12-26 (Jerome: 'just do the RTS for the same wallets'): holder-check fields on the row. A capped curve gets
        hold_would = the verdict the gate would give on the top-20-holder figures. GRAD_HOLDERS live: those figures
        REPLACE top10 / top1 / rts for a capped curve (rts_src 'holders'); a check still loading = unknown, and the key is
        released so the next push re-gates (hold_retry). Uncapped curves keep the history figures."""
        h = getattr(self, "holders", None)
        if h is None:
            return
        if getattr(self, "holders_mode", "off") == "bal":
            return Arm._balances_rec(self, h, curve, rec)
        cur = h.value(curve)
        if cur.get("hold_state") == "none" and rec.get("rts_state") == "capped":
            h.want(curve, 0.0)
            cur = h.value(curve)
        rec.update(cur)
        if rec.get("rts_state") != "capped":
            return
        ready = cur.get("hold_top10") is not None
        cut10, cut1 = getattr(self, "ride_max_top10", 0.0) or 0.0, getattr(self, "ride_max_top1", 0.0) or 0.0
        if not ready:
            would = "holders %s" % cur.get("hold_state")
        elif cut10 > 0 and cur["hold_top10"] >= cut10:
            would = "top10 %.3f >= %.3f" % (cur["hold_top10"], cut10)
        elif cut1 > 0 and cur["hold_top1"] > cut1:
            would = "top1 %.3f > %.3f" % (cur["hold_top1"], cut1)
        elif self.ride_max_rts > 0 and cur.get("hold_rts") is None:
            would = "rts unknown (no holder traded the curve)"
        elif self.ride_max_rts > 0 and cur["hold_rts"] > self.ride_max_rts:
            would = "rts %.3f > %.3f" % (cur["hold_rts"], self.ride_max_rts)
        else:
            would = "pass"
        rec["hold_would"] = would
        if getattr(self, "holders_mode", "off") != "live":
            return
        rec["rts_src"] = "holders"
        if not ready:
            rec["hold_retry"] = True
            rec["rts_state"] = "capped/holders %s" % cur.get("hold_state")
            return
        rec["top10"], rec["top1"], rec["rts"] = cur["hold_top10"], cur["hold_top1"], cur.get("hold_rts")
        if rec["rts"] is None:
            rec["rts_state"] = "capped/holders none traded"

    def _balances_rec(self, h, curve, rec):
        """12-26 (Jerome: 'fix the live version so it counts top holders properly and then run it the way we have
        been'): top10 / top1 for the gate come from real token balances (20 largest token accounts of the mint, grouped
        by owner, the curve's own account left out), read in the background from cap + GRAD_HOLDERS_START_SOL down,
        every GRAD_HOLDERS_REFRESH_S near the cap. The history figures stay on the row as top10_hist / top1_hist.
        A read older than GRAD_HOLDERS_MAX_AGE_S (or none yet) = unknown: skip, key released, next push re-gates.
        Capped / budget curves are left as they were (they skip on rts; no balance reads for them)."""
        rec["top10_hist"], rec["top1_hist"] = rec.get("top10"), rec.get("top1")
        if rec.get("rts_state") in ("capped", "budget"):
            return
        cur = h.value(curve)
        if cur.get("hold_state") == "none":
            h.want(curve, 0.0)
            cur = h.value(curve)
        age = cur.get("hold_age_s")
        rec["top_bal_age_s"], rec["top_bal_reads"] = age, cur.get("hold_checks")
        rec["top_bal_holders"] = cur.get("hold_holders")
        max_age = getattr(self, "holders_max_age_s", grts.BAL_MAX_AGE_S if grts else 15.0)
        if cur.get("hold_top10") is not None and age is not None and age <= max_age:
            rec["top10"], rec["top1"] = cur["hold_top10"], cur["hold_top1"]
            rec["top_src"] = "balances"
            return
        # 12-26 ~06:20 (NISEAI skipped 'balances loading' after jumping into range): an older read (<=
        # GRAD_HOLDERS_MAX_AGE_FAR_S) is used with every token bought on the curve since it started added to top10 AND
        # top1, as if one wallet bought it all: holders can only gain what was bought (transfers aside), so the
        # figures are an upper bound and the gate can only be stricter than a fresh read.
        far = getattr(self, "holders_max_age_far_s", 0.0) or 0.0
        mark = cur.get("hold_mark")
        if (cur.get("hold_top10") is not None and age is not None and age <= far and mark is not None
                and getattr(self, "cum_buy", None) is not None):
            add = max(0.0, Arm._mark(self, curve) - mark) / (grts.SUPPLY if grts else 1e9)
            rec["top10"] = round(cur["hold_top10"] + add, 4)
            rec["top1"] = round(cur["hold_top1"] + add, 4)
            rec["top_src"] = "balances+bought"
            rec["top_bal_bought_pct"] = round(100 * add, 3)
            return
        rec["top10"] = rec["top1"] = None
        rec["top_src"] = "balances %s" % ("stale %.0fs" % age if age is not None else cur.get("hold_state"))
        if cur.get("hold_err"):
            rec["top_bal_err"] = cur["hold_err"]
        rec["hold_retry"] = True

    def rts_gate(self, curve, rec):
        """12-19 (gradfilter lead: no-big-buy rides with round_trip_share <= ~0.30 made +11..15%): rts fields on the
        row; a skip reason when GRAD_RIDE_MAX_RTS > 0 and rts is above it (or unknown, GRAD_RIDE_RTS_UNKNOWN skip)."""
        if self.rts is None:
            return None
        rec.update(self.rts.value(curve))
        rec["rts_cut"] = self.ride_max_rts or None
        if getattr(self, "holders", None) is not None:
            Arm._holders_rec(self, curve, rec)
        cut10 = getattr(self, "ride_max_top10", 0.0) or 0.0
        rec["top10_cut"] = cut10 or None
        if cut10 > 0:
            if rec.get("top10") is None:
                if self.rts_unknown != "fire":
                    if str(rec.get("top_src") or "").startswith("balances "):
                        return "top10 unknown (%s)" % rec["top_src"]
                    return "top10 unknown (history %s, chunks %s)" % (rec.get("rts_state"), rec.get("rts_chunks"))
            elif rec["top10"] >= cut10:
                return "top10 %.3f >= GRAD_RIDE_MAX_TOP10 %.3f" % (rec["top10"], cut10)
        # 12-23 (Jerome): buy only when the biggest net curve holder has <= GRAD_RIDE_MAX_TOP1 of supply (same top1
        # as the logged row, from grad_rts history); unknown is handled exactly like top10 (loading -> retry).
        cut1 = getattr(self, "ride_max_top1", 0.0) or 0.0
        rec["top1_cut"] = cut1 or None
        if cut1 > 0:
            if rec.get("top1") is None:
                if self.rts_unknown != "fire":
                    return "top1 unknown (history %s, chunks %s)" % (rec.get("rts_state"), rec.get("rts_chunks"))
            elif rec["top1"] > cut1:
                return "top1 %.3f > GRAD_RIDE_MAX_TOP1 %.3f" % (rec["top1"], cut1)
        if self.ride_max_rts <= 0:
            return None
        if rec.get("rts") is None:
            if self.rts_unknown == "fire":
                return None
            return "rts unknown (history %s, chunks %s)" % (rec.get("rts_state"), rec.get("rts_chunks"))
        if rec["rts"] > self.ride_max_rts:
            return "rts %.3f > GRAD_RIDE_MAX_RTS %.3f" % (rec["rts"], self.ride_max_rts)
        return None

    def build(self, mode, c, info, tip):
        """Instruction list for one route (nonce first when the wallet has one)."""
        lam = int(self.sol * 1e9)
        st = info["st"]
        exp = cp.expected_tokens(st, lam)
        min_out = max(1, exp * (10_000 - self.slip_bps) // 10_000)
        if mode == "complete":
            cost = gc.complete_cost(c, CURVE_FEE_BPS)
            max_cost = cost["with_fee"] * (10_000 + self.complete_slip_bps) // 10_000
            ixs = gc.complete_crank_buy_ixs(self.b, info["acc"], st, info["creator"],
                                            info.get("fee_recipient") or self.pump_g["fee_recipient"],
                                            c.get("req_token", c["real_token"]), max_cost, lam, min_out, self.micro,
                                            self.cu_complete,
                                            tip=tip, init_uva=not self.pump_g.get("uva_exists", True),
                                            buyback_recipient=self._buyback(info))
            return ixs, {"exp_tokens": exp, "min_out": min_out, "curve_max_cost": max_cost / 1e9,
                         "need_sol": (max_cost + lam) / 1e9}
        ixs = gc.crank_buy_ixs(self.b, info["acc"], st, lam, min_out, self.micro, self.cu_crank, tip=tip)
        return ixs, {"exp_tokens": exp, "min_out": min_out, "need_sol": lam / 1e9}

    def _buyback(self, info):
        """12-17: pump curve buys pay a buyback fee (6062 BuybackFeeRecipientMissing on the legacy buy): one of the
        8 Global.buyback_fee_recipients, picked per curve; None (legacy buy) if the Global has none."""
        rs = (self.pump_g or {}).get("buyback_recipients") or []
        return cp._pick(rs, info["curve"]) if rs else None

    def build_bundle(self, mode, c, info, tip, builder=None, init_uva=None, ask=None):
        """12-17 bundle split: list of instruction lists (complete: curve, crank, buy; race: crank, buy).
        builder / init_uva: the dry run's stand-in payer (copy of the builder with another `me`)."""
        b = builder or self.b
        lam = int(self.sol * 1e9)
        st = info["st"]
        exp = cp.expected_tokens(st, lam)
        min_out = max(1, exp * (10_000 - self.slip_bps) // 10_000)
        meta = {"exp_tokens": exp, "min_out": min_out, "need_sol": lam / 1e9}
        complete = None
        if mode in ("complete", "ride"):
            cost = gc.complete_cost(c, CURVE_FEE_BPS)
            max_cost = cost["with_fee"] * (10_000 + self.complete_slip_bps) // 10_000
            amount = c.get("req_token", c["real_token"])
            if mode == "ride" and ask is not None:
                amount, max_cost = ask
            elif mode == "ride" and c.get("cap_ask"):
                amount, max_cost = c["cap_ask"]
                meta["shred_ws_ask" if c.get("ws_ask") else "shred_cap_ask"] = True
            elif mode == "ride" and self.ride_headroom_pct > 0:
                amount, max_cost, hr = ride_ask(c, self.ride_headroom_pct, self.complete_slip_bps)
                meta["headroom_tokens"] = hr
            if mode == "ride":
                meta.update(ask_tokens=amount, headroom_pct=self.ride_headroom_pct)
            complete = {"creator": info["creator"], "amount": amount, "max_cost": max_cost,
                        "fee_recipient": info.get("fee_recipient") or self.pump_g["fee_recipient"],
                        "init_uva": (not self.pump_g.get("uva_exists", True)) if init_uva is None else init_uva,
                        "cu": self.cu_curve, "buyback_recipient": self._buyback(info)}
            meta.update(curve_max_cost=max_cost / 1e9, need_sol=(max_cost + lam) / 1e9)
            if not self.complete_pool_buy or mode == "ride":   # Jerome 12-17: the budget completes the curve only
                meta.update(exp_tokens=complete["amount"], min_out=None, need_sol=max_cost / 1e9, pool_buy=False)
        if mode == "ride":
            # 12-17 Jerome: complete the curve with a plain buy and never crank ('no incentive to be the migrator'):
            # one tx = curve buy + Jito tip; the crank tx bundle_ixs builds is dropped
            txs = gc.bundle_ixs(b, info["acc"], st, lam, min_out, self.micro, self.cu_crank, self.cu_buy, tip=None,
                                complete=complete, pool_buy=False)[:1]
            if tip:
                txs[0].append(b.tip_ix(tip[0], tip[1]))
            return txs, meta
        txs = gc.bundle_ixs(b, info["acc"], st, lam, min_out, self.micro, self.cu_crank, self.cu_buy, tip=tip,
                            complete=complete, pool_buy=self.complete_pool_buy or mode != "complete")
        return txs, meta

    def _fire_bundle(self, mode, c, info, rec, t0):
        """One Jito bundle (2 or 3 txs) on a recent blockhash; non-bundle routes can't keep it atomic: skipped."""
        variants, sizes, meta = [], {}, {}
        alts = [self.alt] if self.alt else []
        if mode == "ride":
            # Jerome 12-17: no Jito on the ride buy: staked RPC + Sender (Sender tip only)
            tip = (cp._pick(cp.SENDER_TIPS, info["curve"]), RIDE_SENDER_TIP) if self.sender_swqos_url else None
            txs, meta = self.build_bundle(mode, c, info, tip)
            raw, sig, size = gc.compile_tx(self.b.kp, txs[0], self.recent_bh, alts, static_tips=True)
            sizes["fanout:curve"] = size
            if size <= gc.TX_LIMIT:
                variants.append({"route": "fanout", "raws": [raw], "sigs": [sig], "tx_names": ["curve"], "raw": raw,
                                 "sig": sig, "crank_sig": None, "tip_sol": (tip[1] / 1e9) if tip else 0.0,
                                 "route_obj": None, "no_nonce": True, "bundle": False})
        for r in (self.routes if mode != "ride" else ()):
            if r.mode != "bundle":
                continue
            tip = r.tip(info["curve"] + r.name)
            txs, meta = self.build_bundle(mode, c, info, tip)
            names = (("curve",) if mode == "ride" else
                     COMPLETE_ONLY_NAMES if mode == "complete" and not self.complete_pool_buy
                     else BUNDLE_TX_NAMES[len(txs)])
            raws, sigs = [], []
            for name, ixs in zip(names, txs):
                raw, sig, size = gc.compile_tx(self.b.kp, ixs, self.recent_bh, alts)
                raws.append(raw)
                sigs.append(sig)
                sizes["%s:%s" % (r.name, name)] = size
            if all(sizes["%s:%s" % (r.name, n)] <= gc.TX_LIMIT for n in names):
                variants.append({"route": r.name, "raws": raws, "sigs": sigs, "tx_names": list(names),
                                 "raw": raws[0], "sig": sigs[-1], "crank_sig": sigs[names.index("crank")] if "crank" in names else None,
                                 "tip_sol": (tip[1] / 1e9) if tip else 0.0, "route_obj": r, "no_nonce": True,
                                 "bundle": True})
        cu = (self.cu_curve if mode == "ride" else self.cu_crank + (self.cu_curve if mode == "complete" else 0) + (
            0 if mode == "complete" and not self.complete_pool_buy else self.cu_buy))
        fee_sol = self.micro * cu / 1e15 + max([v["tip_sol"] for v in variants] or [0])
        rec.update(meta)
        rec.update({"sizes": sizes, "fee_sol": round(fee_sol, 6), "ms_signed": round(1000 * (self.clock() - t0), 1),
                    "nonce": False, "bundle": True, "pool": info["acc"]["pool"]})
        if not variants:
            return self._skip(rec, "no bundle route (GRAD_ROUTES needs jito) or a tx over %d bytes" % gc.TX_LIMIT)
        if mode == "ride" and meta.get("curve_max_cost", 1.0) < self.ride_min_sol:
            # 12-17 first live ride: a dust completion (15k tokens) lost -0.0047 SOL in fees, no upside
            return self._skip(rec, "ride: completion costs %.4f < GRAD_RIDE_MIN_SOL %.3f (dust)" % (
                meta.get("curve_max_cost", 0.0), self.ride_min_sol))
        why = self._block_why(rec, info)      # 12-23: again right before the send (a block can land meanwhile)
        if why:
            self.fired.pop((info["curve"], mode), None)
            return self._skip(rec, why)
        if not self.fire:
            return self._dry_bundle(mode, info, rec, variants[0], c)
        if mode == "ride" and not self.ride_fire:
            # 12-21 Jerome: ride MEASURE only while the bundle tester stays armed (GRAD_RIDE_FIRE=0)
            self.sn["ride_measure_skip"] = self.sn.get("ride_measure_skip", 0) + 1
            return self._skip(rec, "ride measure only (GRAD_RIDE_FIRE=0)")
        why = self._armed_block(rec, meta["need_sol"] + fee_sol + self.reserve_sol)
        if why:
            return self._skip(rec, why)
        target = self._trade_ride if mode == "ride" else self._trade
        threading.Thread(target=target, args=(mode, info, rec, variants), daemon=True).start()

    def _sim_txs(self, v, tok_ata, pre):
        """v['sim_payer'] (dry complete, 12-17): the curve tx (first) is simmed as a funded stand-in's tx."""
        out = []
        for i, (name, raw) in enumerate(zip(v["tx_names"], v["raws"])):
            if i == 0 and v.get("sim_payer"):
                sp = v["sim_payer"]
                sp_pre = (self.rpc("getBalance", [sp["addr"], {"commitment": "processed"}]) or {}).get("value")
                sim = self.simulate(v["sim_raw"], sp["tok_ata"], me=sp["addr"]) or {}
                sv = sim_view(sim.get("value") or {}, sp_pre)
                sv.update(tx=name, slot=(sim.get("context") or {}).get("slot"), standin=True)
                out.append(sv)
                continue
            sim = self.simulate(raw, tok_ata) or {}
            sv = sim_view(sim.get("value") or {}, pre)
            sv.update(tx=name, slot=(sim.get("context") or {}).get("slot"))
            out.append(sv)
        return out

    def _dry_bundle(self, mode, info, rec, v, c=None):
        """Each bundle tx simulated ALONE (no public bundle simulation): the first should pass now; the later ones
        need the earlier ones' state (pool exists only after the crank), so all are re-simmed at RESIM_WAITS: once a
        rival has migrated, the buy tx sim shows our real ixs + tokens vs expected (min_out calibration)."""
        tok_ata = cp.ata(self.b.me, info["prog"], info["mint"])
        try:
            pre = self.balance()
            rec["sim_curve"] = self.curve_seen(info["curve"])
            if mode in ("complete", "ride") and getattr(self, "sim_standin", False) and pre < int(rec.get("need_sol", 0) * 1e9) + 10_000_000:
                v = self._standin(mode, c, info, rec, v)
            rec["sims"] = self._sim_txs(v, tok_ata, pre)
            rec["sim"] = rec["sims"][0]
            rec["sim_route"] = v["route"]
            if mode == "complete" and getattr(self, "sim_joint", True):
                try:
                    j = self._joint_sim(mode, c, info, rec, v, pre)
                except Exception as e:  # noqa: BLE001
                    j = {"tx": "curve+crank", "err": {"error": repr(e)[:160]}}
                if j:
                    rec["sims"].append(j)
                    rec["joint"] = j
            if mode == "race" and getattr(self, "sim_fork", False) and gfork is not None and gfork.available():
                try:
                    rec["race_fork"] = self._race_fork(info, rec)
                except Exception as e:  # noqa: BLE001
                    rec["race_fork"] = {"ok": False, "error": repr(e)[:160]}
            rec["wallet_sol"] = pre / 1e9
        except Exception as e:     # noqa: BLE001
            rec["sim"] = {"error": repr(e)[:200]}
        try:
            rec["pool_existed"] = self.account(info["acc"]["pool"], "processed") is not None
        except Exception:          # noqa: BLE001
            rec["pool_existed"] = None
        rec["would_trade"] = True
        self.write(rec)
        self.log("[garm] DRY BUNDLE %s %s rem %.3f SOL: %s | pool existed %s" % (
            mode, (info.get("mint") or "")[:8], rec["rem_sol"], " ".join(
                "%s=%s" % (x.get("tx"), "noop" if x.get("crank_noop") else (x.get("err") or "OK"))
                for x in rec.get("sims") or []), rec["pool_existed"]))
        if mode == "ride":
            threading.Thread(target=self._ride_dry, args=(info, rec), daemon=True).start()
            return
        threading.Thread(target=self._resim_bundle, args=(mode, info, rec, v, tok_ata, c), daemon=True).start()
        threading.Thread(target=self._after, args=(mode, info, rec), daemon=True).start()

    def _joint_sim(self, mode, c, info, rec, v, pre):
        """12-17 Jerome ('make sure the simulated completion and migration is working first'): bundle txs are simmed
        ALONE, so the crank tx always says 6006 BondingCurveNotComplete before the completion (and 'already
        migrated' after a rival's), i.e. our MigrateV2 never actually ran in the dry run. This sims the curve buy AND
        MigrateV2 in ONE unsigned tx (sigVerify off, never sent) by the same payer (stand-in if the wallet is short,
        it is also the crank's user), so the node runs our completion then our migration on the same state.
        Returns a sims entry tx 'curve+crank' with err / units / SOL spent / tokens + pool_created (pool account
        exists after the sim) + size; 'too big' if the joint tx is over the packet limit (then a local fork is
        needed)."""
        sp = v.get("sim_payer")
        addr = sp["addr"] if sp else self.b.me
        if sp:
            import copy
            b = copy.copy(self.b)
            b.me = addr
            b.nonce_pub = None
            uva = cp.pda([b"user_volume_accumulator", cp.key(addr)], gc.PUMP)
            init_uva = self.account(uva, "processed") is None
        else:
            b, init_uva = self.b, None
        info2 = dict(info, acc=dict(info["acc"], user=addr))
        txs, _ = self.build_bundle(mode, c, info2, None, builder=b, init_uva=init_uva)
        cu = min(1_400_000, self.cu_curve + self.cu_crank)
        ixs = b.budget(self.micro, cu) + list(txs[0][2:]) + list(txs[1][2:])
        raw = gc.unsigned_tx(addr, ixs, self.recent_bh, [self.alt] if self.alt else [])
        size = len(base64.b64decode(raw))
        out = {"tx": "curve+crank", "size": size, "standin": bool(sp)}
        if size > gc.TX_LIMIT:
            out["err"] = {"too_big": size}
            return out
        tok_ata = cp.ata(addr, info["prog"], info["mint"])
        pool = info["acc"]["pool"]
        me_pre = pre if not sp else (self.rpc("getBalance", [addr, {"commitment": "processed"}]) or {}).get("value")
        sim = self.rpc("simulateTransaction", [raw, {
            "encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True, "commitment": "processed",
            "accounts": {"encoding": "base64", "addresses": [addr, tok_ata, pool]}}]) or {}
        val = sim.get("value") or {}
        out.update(sim_view(val, me_pre))
        accs = val.get("accounts") or []
        out["pool_created"] = bool(len(accs) > 2 and accs[2])
        out["slot"] = (sim.get("context") or {}).get("slot")
        if mode == "complete":
            out["curve_check"] = self._curve_check(b, addr, txs, info, c, me_pre)
            if getattr(self, "sim_fork", False) and gfork is not None and gfork.available():
                try:
                    a = info["acc"]
                    out["fork"] = gfork.run(self.rpc, addr, [txs[0], txs[1]], min_slot=rec.get("slot"), watch={
                        "pool": a["pool"], "pool_base": a["pool_base_token_account"],
                        "pool_quote": a["pool_quote_token_account"], "curve": a["bonding_curve"],
                        "tok": cp.ata(addr, info["prog"], info["mint"])})
                except Exception as e:  # noqa: BLE001
                    out["fork"] = {"ok": False, "error": repr(e)[:160]}
        return out

    def _race_fork(self, info, rec):
        """12-17 Jerome ('I do plan to arm the race side too'): the race bundle's txs are simmed ALONE on the RPC
        node, so our MigrateV2 sims 6006 until the node sees the completion and our pool buy can only be simmed
        after a rival migrated. This runs crank tx THEN buy tx on a local mainnet copy (grad_fork) at >= the push
        slot, our real wallet as payer, topped up ON THE FORK ONLY to the buy + 0.1 SOL. pool_existed_before = a
        rival had already migrated at the fork slot (our crank is then a no-op, the buy lands behind the winner);
        tokens = our token account after - before, compared with exp_tokens / min_out."""
        txs, meta = self.build_bundle("race", None, info, None)
        a = info["acc"]
        tok = cp.ata(self.b.me, info["prog"], info["mint"])
        f = gfork.run(self.rpc, self.b.me, [txs[0], txs[1]], min_slot=rec.get("slot"),
                      fund_lamports=int((meta["need_sol"] + 0.1) * 1e9), watch={
                          "pool": a["pool"], "pool_base": a["pool_base_token_account"],
                          "pool_quote": a["pool_quote_token_account"], "curve": a["bonding_curve"], "tok": tok})
        got = (f.get("tok") or 0) - (f.get("tok_before") or 0)
        f["tokens"] = got if f.get("ok") else None
        f["exp_tokens"], f["min_out"] = meta.get("exp_tokens"), meta.get("min_out")
        f["tok_vs_exp"] = round(got / meta["exp_tokens"], 4) if f.get("ok") and meta.get("exp_tokens") else None
        return f

    def _curve_check(self, b, addr, txs, info, c, me_pre):
        """12-17 (joint sim: our curve buy passes, our MigrateV2 then fails 6006 BondingCurveNotComplete in 13 of 26):
        why is the curve not complete after our buy? A failed joint sim returns no post-state, so this sims the
        curve tx ALONE once more with the bonding curve in the returned accounts and records the curve the node
        had just before (pre), what we asked for (ask tokens, max SOL), and the curve right after our buy (post:
        complete flag, real tokens / SOL left). post complete False + real_token > 0 = our buy left tokens on it."""
        curve = info["acc"]["bonding_curve"]
        mx = gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] * (10_000 + self.complete_slip_bps) // 10_000
        out = {"ask": c.get("req_token", c["real_token"]), "ask_max_sol": mx / 1e9, "push_real_token": c.get("real_token")}
        try:
            r = self.rpc("getAccountInfo", [curve, {"encoding": "base64", "commitment": "processed"}]) or {}
            acc = r.get("value")
            pre = gc.parse_curve(base64.b64decode(acc["data"][0])) if acc else None
            out["pre"] = {k: pre[k] for k in ("complete", "real_token", "real_quote", "virtual_token", "virtual_quote")} \
                if pre else None
            out["pre_slot"] = (r.get("context") or {}).get("slot")
            ixs = b.budget(self.micro, self.cu_curve) + list(txs[0][2:])
            raw = gc.unsigned_tx(addr, ixs, self.recent_bh, [self.alt] if self.alt else [])
            tok_ata = cp.ata(addr, info["prog"], info["mint"])
            sim = self.rpc("simulateTransaction", [raw, {
                "encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True, "commitment": "processed",
                "accounts": {"encoding": "base64", "addresses": [addr, tok_ata, curve]}}]) or {}
            val = sim.get("value") or {}
            sv = sim_view(val, me_pre)
            out.update(curve_err=sv["err"], got_tokens=sv["tokens"], sol_spent=sv["sol_spent"],
                       sim_slot=(sim.get("context") or {}).get("slot"))
            accs = val.get("accounts") or []
            post = gc.parse_curve(base64.b64decode(accs[2]["data"][0])) if len(accs) > 2 and accs[2] else None
            out["post"] = {k: post[k] for k in ("complete", "real_token", "real_quote")} if post else None
        except Exception as e:  # noqa: BLE001
            out["error"] = repr(e)[:120]
        return out

    def sim_payer(self, need_lam, exclude=()):
        """12-17 (Jerome's wallet ~0.59 SOL, complete buys ~4.7 SOL: curve sims failed Custom 1 = insufficient funds):
        a system-owned, data-less account holding >= need, from GRAD_SIM_PAYER (comma list) then pump's Global
        accounts (withdraw authority, fee / reserved / buyback recipients). Read once a minute. Simulation only
        (sigVerify off): nothing is signed or sent as that account. None if none is funded enough."""
        now = time.time()
        if getattr(self, "_sp_cache", None) is None or now - self._sp_cache[0] > 60:
            g = self.pump_g or {}
            cands = [x.strip() for x in os.environ.get("GRAD_SIM_PAYER", "").split(",") if x.strip()]
            cands += [g.get("withdraw_authority"), g.get("fee_recipient")] + list(g.get("fee_recipients") or []) \
                + list(g.get("reserved_recipients") or []) + list(g.get("buyback_recipients") or [])
            cands = list(dict.fromkeys(a for a in cands if a))[:100]
            r = self.rpc("getMultipleAccounts", [cands, {"encoding": "base64", "commitment": "processed",
                                                         "dataSlice": {"offset": 0, "length": 0}}]) or {}
            rich = []
            for a, acc in zip(cands, r.get("value") or []):
                if acc and acc.get("owner") == gc.SYSTEM and not acc.get("space", 0) and not acc.get("executable"):
                    rich.append((a, int(acc.get("lamports") or 0)))
            self._sp_cache = (now, rich)
        ok = [(a, lam) for a, lam in self._sp_cache[1] if a not in exclude and lam >= need_lam]
        return max(ok, key=lambda x: x[1]) if ok else None

    def _standin(self, mode, c, info, rec, v):
        """Dry complete with a wallet short of the curve buy: rebuild the curve tx (first bundle tx) with a funded
        stand-in as user + payer, unsigned. Its sim gives the real SOL spent / tokens / errors of our ixs."""
        import copy
        need = int(rec.get("need_sol", 0) * 1e9) + 50_000_000
        fee_r = info.get("fee_recipient") or self.pump_g["fee_recipient"]
        sp = self.sim_payer(need, exclude={fee_r, self._buyback(info)})
        if not sp:
            rec["sim_payer"] = None
            rec["sim_payer_why"] = "no funded stand-in (set GRAD_SIM_PAYER)"
            return v
        addr, lam = sp
        b = copy.copy(self.b)
        b.me = addr
        b.nonce_pub = None
        uva = cp.pda([b"user_volume_accumulator", cp.key(addr)], gc.PUMP)
        txs, _ = self.build_bundle(mode, c, info, None, builder=b,
                                   init_uva=self.account(uva, "processed") is None)
        raw = gc.unsigned_tx(addr, txs[0], self.recent_bh, [self.alt] if self.alt else [])
        rec["sim_payer"] = addr
        rec["sim_payer_sol"] = round(lam / 1e9, 3)
        return dict(v, sim_payer={"addr": addr, "tok_ata": cp.ata(addr, info["prog"], info["mint"])}, sim_raw=raw)

    def _resim_bundle(self, mode, info, rec, v, tok_ata, c=None):
        tries = []
        keys = ("tx", "err", "units", "tokens", "crank_noop", "slot", "pool_created", "sol_spent")
        for wait in RESIM_WAITS:
            self.sleep(wait)
            try:
                sims = self._sim_txs(v, tok_ata, None)
                if mode == "complete" and c is not None and getattr(self, "sim_joint", True):
                    try:
                        j = self._joint_sim(mode, c, info, rec, v, None)
                    except Exception as e:  # noqa: BLE001
                        j = {"tx": "curve+crank", "err": {"error": repr(e)[:160]}}
                    if j:
                        sims.append(j)
                tries.append({"wait_s": wait, "curve": self.curve_seen(info["curve"]),
                              "sims": [{k: x.get(k) for k in keys} | {"logs": (x.get("logs") or [])[-3:]}
                                       for x in sims]})
            except Exception as e:  # noqa: BLE001
                tries.append({"wait_s": wait, "error": repr(e)[:200]})
        buy_ok = [x for t in tries for x in t.get("sims") or [] if x["tx"] == "buy" and not x.get("err")]
        self.write({"kind": "garm_resim", "mode": mode, "curve": info["curve"], "mint": info.get("mint"),
                    "push_slot": rec.get("slot"), "first": rec.get("sim_curve"), "bundle": True, "tries": tries,
                    "exp_tokens": rec.get("exp_tokens"),
                    "buy_tokens": buy_ok[0].get("tokens") if buy_ok else None})
        self.log("[garm] RESIM BUNDLE %s push slot %s: %s" % ((info.get("mint") or "")[:8], rec.get("slot"), " | ".join(
            "%.1fs %s" % (t["wait_s"], " ".join("%s=%s" % (x["tx"], "noop" if x.get("crank_noop") else
                                                          (x.get("err") or "OK")) for x in t.get("sims") or []))
            for t in tries)))

    def _send_bundle(self, v, done):
        r = v["route_obj"]
        fn = getattr(r, "send_bundle", None)
        if fn:
            return fn(v["raws"], done)

        def go():
            t = time.time()
            try:
                res = r.http.post(r.url, {"jsonrpc": "2.0", "id": 1, "method": "sendBundle",
                                          "params": [v["raws"], {"encoding": "base64"}]}, r.headers)
                err = res.get("error")
                out = {"route": r.name, "ms": round(1000 * (time.time() - t), 1), "bundle_id": res.get("result"),
                       "error": err.get("message") if isinstance(err, dict) else err}
            except Exception as e:  # noqa: BLE001
                out = {"route": r.name, "ms": round(1000 * (time.time() - t), 1), "error": repr(e)[:160]}
            done(out)
        threading.Thread(target=go, daemon=True).start()

    def _fire(self, mode, c, info, rec, t0):
        if self.split:
            return self._fire_bundle(mode, c, info, rec, t0)
        bh = self.nonce_bh or self.recent_bh
        variants, sizes = [], {}
        meta = {}
        for r in self.routes:
            tip = r.tip(info["curve"] + r.name)
            ixs, meta = self.build(mode, c, info, tip)
            raw, sig, size = gc.compile_tx(self.b.kp, ixs, bh, [self.alt] if self.alt else [])
            no_nonce = False
            if size > gc.TX_LIMIT and r.mode == "bundle" and self.b.nonce_pub and self.recent_bh:
                # 12-17: MigrateV2 needs 2 more accounts (boost vault), so complete+crank+buy is 1,242+ B with the
                # nonce advance. The Jito route drops the nonce and signs on a recent blockhash; the nonce routes
                # stay over the limit and are skipped, so only this one version exists (no double landing).
                saved, self.b.nonce_pub = self.b.nonce_pub, None
                try:
                    ixs, meta = self.build(mode, c, info, tip)
                finally:
                    self.b.nonce_pub = saved
                raw, sig, size = gc.compile_tx(self.b.kp, ixs, self.recent_bh, [self.alt] if self.alt else [])
                no_nonce = True
            sizes[r.name + ("(no nonce)" if no_nonce else "")] = size
            if size <= gc.TX_LIMIT:
                variants.append({"route": r.name, "raw": raw, "sig": sig, "tip_sol": (tip[1] / 1e9) if tip else 0.0,
                                 "route_obj": r, "no_nonce": no_nonce})
        cu = self.cu_complete if mode == "complete" else self.cu_crank
        fee_sol = self.micro * cu / 1e15 + max([v["tip_sol"] for v in variants] or [0])
        rec.update(meta)
        rec.update({"sizes": sizes, "fee_sol": round(fee_sol, 6), "ms_signed": round(1000 * (self.clock() - t0), 1),
                    "nonce": bool(self.nonce_bh), "pool": info["acc"]["pool"]})
        if not variants:
            return self._skip(rec, "no route fits %d bytes" % gc.TX_LIMIT)
        why = self._block_why(rec, info)
        if why:
            self.fired.pop((info["curve"], mode), None)
            return self._skip(rec, why)
        if not self.fire:
            return self._dry(mode, c, info, rec, variants)
        why = self._armed_block(rec, meta["need_sol"] + fee_sol + self.reserve_sol)
        if why:
            return self._skip(rec, why)
        threading.Thread(target=self._trade, args=(mode, info, rec, variants), daemon=True).start()

    # -- dry run ------------------------------------------------------------------------------------------------
    def _dry(self, mode, c, info, rec, variants):
        v = variants[0]
        tok_ata = cp.ata(self.b.me, info["prog"], info["mint"])
        try:
            pre = self.balance()
            rec["sim_curve"] = self.curve_seen(info["curve"])
            sim = self.simulate(v["raw"], tok_ata)
            rec["sim_route"] = v["route"]
            rec["sim"] = sim_view((sim or {}).get("value") or {}, pre)
            rec["sim"]["slot"] = ((sim or {}).get("context") or {}).get("slot")
            rec["wallet_sol"] = pre / 1e9
        except Exception as e:     # noqa: BLE001
            rec["sim"] = {"error": repr(e)[:200]}
        if mode == "race" and NOT_COMPLETE in json.dumps((rec.get("sim") or {}).get("err")):
            threading.Thread(target=self._resim, args=(mode, info, rec, v, tok_ata), daemon=True).start()
        try:
            rec["pool_existed"] = self.account(info["acc"]["pool"], "processed") is not None
        except Exception:          # noqa: BLE001
            rec["pool_existed"] = None
        rec["would_trade"] = True
        self.write(rec)
        self.log("[garm] DRY %s %s rem %.3f SOL: sim %s units %s tokens %s spent %s | pool existed %s" % (
            mode, (info.get("mint") or "")[:8], rec["rem_sol"], (rec["sim"].get("err") or "OK"),
            rec["sim"].get("units"), rec["sim"].get("tokens"), rec["sim"].get("sol_spent"), rec["pool_existed"]))
        threading.Thread(target=self._after, args=(mode, info, rec), daemon=True).start()

    # -- ride (dry only) ----------------------------------------------------------------------------------------
    def _ride_bag(self, rec):
        """Our bag + SOL spent: the curve sim if it passed, else the curve maths at the trigger (est)."""
        sim = rec.get("sim") or {}
        if not sim.get("err") and sim.get("tokens") and sim.get("sol_spent"):
            return int(sim["tokens"]), float(sim["sol_spent"]), "sim"
        rem = rec.get("rem_sol_after") if rec.get("trigger") in ("shred", "touch") else rec.get("rem_sol")
        return int(rec.get("rt") or 0), float(rem or 0), "est"

    def _ride_wait(self, info, t0, limit_s=None, after_slot=None, after_t=None):
        """First sign of the migration: forwarded shred migration, else the pool account appearing (poll 0.25 s).
        None after limit_s (default GRAD_RIDE_WATCH_S).
        12-26 (Ax5DHMF6): a shred migration seen BEFORE our buy is a failed early attempt (a curve can't migrate before
        it's complete, and our buy completes it), so it is ignored: slot below after_slot (our landing slot; the same
        slot can be a real migration behind our buy), else, with no slots, seen before after_t (when we fired)."""
        pool, curve = info["acc"]["pool"], info["curve"]
        limit_s = self.ride_watch_s if limit_s is None else limit_s
        n = 0
        stale_noted = False
        while self.clock() - t0 < limit_s:
            m = self.migs.get(curve)
            if m and ride_mig_stale(m, after_slot, after_t):
                if not stale_noted:
                    stale_noted = True
                    self.log("[garm] RIDE %s ignoring a migration seen before our buy (slot %s, our landing slot %s): "
                             "failed early attempt" % ((info.get("mint") or "")[:8], m.get("slot"), after_slot))
                m = None
            if m:
                return dict(m, ms_after_trigger=round(1000 * (m["t"] - t0), 1))
            if n % 4 == 0:       # pool poll every ~1 s (RPC); shreds checked every 0.25 s
                try:
                    if self.account(pool, "processed") is not None:
                        t = self.clock()
                        return {"t": t, "by": "pool_poll", "ms_after_trigger": round(1000 * (t - t0), 1)}
                except Exception:  # noqa: BLE001
                    pass
            n += 1
            self.sleep(0.25)
        return None

    @rpc_lo
    def _ride_dry(self, info, rec):
        """12-17 Jerome ride: we'd complete the curve (plain buy, no crank), holders are frozen until someone
        migrates, and we sell the moment the migration shows. Dry: wait for the real migration, then price our bag
        on the pool's first states: 'open' (right after the migration tx), 'bundle' (after the txs sitting right
        behind the migration in the block = its bundle, e.g. a big first buy: where our sell lands at best) and
        'slot_end' (after every pool tx of the migration slot: our sell lands in the next slot). Vault + boost."""
        t0 = rec.get("t") or self.clock()
        tokens, spent, bag_src = self._ride_bag(rec)
        out = {"kind": "garm_ride", "curve": info["curve"], "mint": info.get("mint"), "pool": info["acc"]["pool"],
               "trigger": rec.get("trigger"), "push_slot": rec.get("slot"), "rem_sol": rec.get("rem_sol"),
               "tokens": tokens, "spent_sol": round(spent, 6), "bag_src": bag_src, "fee_sol": rec.get("fee_sol"),
               "watch_s": self.ride_watch_s}
        try:
            seen = self._ride_wait(info, t0, after_t=t0)
            out["migrated"] = bool(seen)
            if not seen:
                out["exit"] = "no migration in watch window (bag frozen)"
                self.write(out)
                return
            out["mig_seen"] = {k: seen.get(k) for k in ("by", "slot", "pos", "ms", "payer", "ms_after_trigger")}
            self.sleep(RIDE_SETTLE_S)
            out.update(self.ride_states(info, tokens, spent, rec.get("fee_sol") or 0.0))
            if out.get("mig_slot") and rec.get("slot"):
                out["mig_lag_slots"] = out["mig_slot"] - rec["slot"]
            try:     # who completed the curve vs the migration (dry: a rival completer bundled with the
                     # migration would have FAILED if we had completed first, so those rows say little)
                if out.get("mig_sig"):
                    sp = slot_position(self.rpc, info["curve"], out["mig_sig"], out["mig_slot"])
                    out["slotpos"] = sp
                    same = sp.get("complete_slot") == out["mig_slot"] and sp.get("idx_gap") is not None \
                        and 0 < sp["idx_gap"] <= RIDE_BUNDLE_MAX
                    out["completer_bundled"] = bool(same)
                    out["complete_to_mig_slots"] = sp.get("mig_after_complete_slots")
            except Exception as e:  # noqa: BLE001
                out["slotpos_error"] = repr(e)[:160]
            out["exit"] = "migrated"
        except Exception as e:      # noqa: BLE001
            out["error"] = repr(e)[:300]
        self.write(out)
        b = out.get("net_bundle_pct")
        self.log("[garm] RIDE %s mig %s (%s, lag %s slots) big buy %s | net open %s%% bundle %s%% slot_end %s%%" % (
            (info.get("mint") or "")[:8], out.get("migrated"), (out.get("mig_seen") or {}).get("by"),
            out.get("mig_lag_slots"), out.get("big_buy_sol"), out.get("net_open_pct"), b, out.get("net_slot_end_pct")))

    def ride_states(self, info, tokens, spent, fee_sol):
        st, pool = info["st"], info["acc"]["pool"]
        sigs, _n, _full = gc.oldest_sigs(self.rpc, pool)
        sigs = [x for x in sigs if not x.get("err")][:12]
        txs = [self.rpc("getTransaction", [x["signature"], {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                                            "commitment": "confirmed"}]) for x in sigs]
        rows = pool_states(txs, pool, [x["signature"] for x in sigs])
        acc = self.account(pool, "confirmed")
        vq = gc_pool_virtual_quote(acc)
        out = {"virtual_quote_sol": round(vq / 1e9, 4) if vq is not None else None}
        mig = next((r for r in rows if r["migration"]), None)
        if not mig or mig.get("base") is None:
            out["ride_error"] = "migration tx not found among the pool's first txs"
            return out
        out.update(mig_slot=mig["slot"], mig_sig=mig["sig"], mig_payer=mig["payer"])
        blk = self.rpc("getBlock", [mig["slot"], {"encoding": "json", "transactionDetails": "signatures",
                                                  "rewards": False, "maxSupportedTransactionVersion": 1,
                                                  "commitment": "confirmed"}]) or {}
        order = {sg: i for i, sg in enumerate(blk.get("signatures") or [])}
        mi = order.get(mig["sig"])
        same = [r for r in rows if r["slot"] == mig["slot"] and r is not mig and r.get("base") is not None]
        same.sort(key=lambda r: order.get(r["sig"], 1 << 30))
        bund = [r for r in same if mi is not None and r["sig"] in order and 0 < order[r["sig"]] - mi <= RIDE_BUNDLE_MAX]
        # contiguous only: stop at the first gap
        keep, want = [], (mi or 0) + 1
        for r in bund:
            if order[r["sig"]] != want:
                break
            keep.append(r)
            want += 1
        out["bundle_txs"] = [{"idx_after_mig": order[r["sig"]] - mi, "payer": r["payer"], "sol_in": r["sol_in"]}
                             for r in keep]
        out["slot_txs_after_mig"] = [{"idx": order.get(r["sig"]), "payer": r["payer"], "sol_in": r["sol_in"]}
                                     for r in same]
        big = [r["sol_in"] for r in keep if (r["sol_in"] or 0) >= BIG_BUY_SOL]
        out["big_buy_sol"] = max(big) if big else 0.0
        nxt = [r for r in rows if r["slot"] > mig["slot"] and r.get("base") is not None]
        out["next_slot_first"] = {"slot": nxt[0]["slot"], "payer": nxt[0]["payer"], "sol_in": nxt[0]["sol_in"]} \
            if nxt else None
        boost = vq or 0
        for name, r in (("open", mig), ("bundle", keep[-1] if keep else mig), ("slot_end", same[-1] if same else mig)):
            val = cp.amount_out(int(tokens), r["base"], r["quote"] + boost, st["fee_bps"]) / 1e9 if tokens else None
            out["val_%s_sol" % name] = round(val, 6) if val is not None else None
            out["quote_%s_sol" % name] = round(r["quote"] / 1e9, 4)
            if val is not None and spent > 0:
                net = val - spent - fee_sol
                out["net_%s_sol" % name] = round(net, 6)
                out["net_%s_pct" % name] = round(100 * net / spent, 2)
        return out

    def pool_old(self, pool, push_slot):
        """12-17: a race fired on a curve migrated ~2.06M slots (~9 days) earlier (pool 5bZEP9..., buy 6040 behind
        9 days of trading). A pool that doesn't exist -> None (fast path, one read). A pool that exists may still be
        a rival's migration 1-2 slots ago (Jerome: still in the race), so look at its txs: any tx more than
        OLD_POOL_SLOTS before the push = old pool -> {pool_age_slots, pool_oldest_seen_slot}; else None."""
        if self.account(pool) is None:
            return None
        r = self.rpc("getSignaturesForAddress", [pool, {"limit": 100, "commitment": "confirmed"}]) or []
        slots = [x.get("slot") for x in (r if isinstance(r, list) else []) if x.get("slot")]
        if slots and min(slots) < push_slot - OLD_POOL_SLOTS:
            return {"pool_age_slots": push_slot - min(slots), "pool_oldest_seen_slot": min(slots)}
        return None

    def simulate(self, raw, tok_ata, me=None):
        return self.rpc("simulateTransaction", [raw, {
            "encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True, "commitment": "processed",
            "accounts": {"encoding": "base64", "addresses": [me or self.b.me, tok_ata]}}])

    def curve_seen(self, curve):
        """The curve as the RPC node sees it right before the sim (slot, complete, real reserves)."""
        r = self.rpc("getAccountInfo", [curve, {"encoding": "base64", "commitment": "processed"}]) or {}
        v = r.get("value")
        c = gc.parse_curve(base64.b64decode(v["data"][0])) if v else None
        out = {"slot": (r.get("context") or {}).get("slot"), "exists": bool(v)}
        if c:
            out.update(complete=c["complete"], rq=c["real_quote"], rt=c["real_token"])
        return out

    def _resim(self, mode, info, rec, v, tok_ata):
        """12-17 diagnostic: race sim said BondingCurveNotComplete although the push said complete. Re-run the same
        tx a few times: if it turns OK / 'already migrated', the RPC node was behind the push (timing), not a bug."""
        tries = []
        for wait in RESIM_WAITS:
            self.sleep(wait)
            try:
                cs = self.curve_seen(info["curve"])
                sim = self.simulate(v["raw"], tok_ata) or {}
                sv = sim_view(sim.get("value") or {}, None)
                tries.append({"wait_s": wait, "curve": cs, "slot": (sim.get("context") or {}).get("slot"),
                              "err": sv["err"], "crank_noop": sv["crank_noop"], "logs": sv["logs"][:4]})
            except Exception as e:  # noqa: BLE001
                tries.append({"wait_s": wait, "error": repr(e)[:200]})
        self.write({"kind": "garm_resim", "mode": mode, "curve": info["curve"], "mint": info.get("mint"),
                    "push_slot": rec.get("slot"), "first": rec.get("sim_curve"), "tries": tries})
        self.log("[garm] RESIM %s push slot %s: %s" % ((info.get("mint") or "")[:8], rec.get("slot"), " | ".join(
            "%.1fs slot %s complete %s -> %s" % (t["wait_s"], t.get("slot"), (t.get("curve") or {}).get("complete"),
                                                  "noop" if t.get("crank_noop") else (t.get("err") or "OK"))
            for t in tries)))

    @rpc_lo
    def _after(self, mode, info, rec, our_sig=None):
        """HOLD_S later: pool reserves, would-be sell value of the simulated bag, the pool's first txs."""
        self.sleep(self.hold_s)
        out = {"kind": "garm_after", "mode": mode, "curve": info["curve"], "mint": info.get("mint"),
               "pool": info["acc"]["pool"], "t": round(self.clock(), 3), "push_slot": rec.get("slot")}
        try:
            out.update(self.pool_report(info, (rec.get("sim") or {}).get("tokens"),
                                        (rec.get("sim") or {}).get("sol_spent")))
            # 12-17 Jerome: 'if it's migrated within 1 to 2 slots we're still in the race'. The dry sim can't show
            # that (node lags the push), so log where the winning migration landed vs the slot of our push.
            if out.get("mig_slot") is not None and rec.get("slot") is not None:
                out["mig_lag_slots"] = out["mig_slot"] - rec["slot"]
            if out.get("complete_slot") is not None and rec.get("slot") is not None:
                out["push_lag_slots"] = rec["slot"] - out["complete_slot"]   # our WS push slot - completing slot
        except Exception as e:     # noqa: BLE001
            out["error"] = repr(e)[:200]
        self.write(out)
        return out

    def pool_report(self, info, tokens, sol_spent):
        st, out = info["st"], {}
        accs = (self.rpc("getMultipleAccounts", [[st["pool"]["base_vault"], st["pool"]["quote_vault"]],
                                                 {"encoding": "base64", "commitment": "confirmed"}]) or {}).get("value")
        if accs and accs[0] and accs[1]:
            import base64
            b = token_amount(base64.b64decode(accs[0]["data"][0]))
            q = token_amount(base64.b64decode(accs[1]["data"][0]))
            out.update(base_res=b, quote_sol=round(q / 1e9, 4))
            if tokens and b and q:
                val = cp.amount_out(int(tokens), b, q, st["fee_bps"]) / 1e9
                out["sell_value_sol"] = round(val, 6)
                if sol_spent is not None:
                    out["net_sol"] = round(val - sol_spent, 6)
                    out["net_pct"] = round(100 * (val - sol_spent) / sol_spent, 2) if sol_spent > 0 else None
        sigs, _n, full = gc.oldest_sigs(self.rpc, st["addr"])
        oldest = [s["signature"] for s in sigs][:4]
        out["pool_sigs_reached_start"] = full
        txs = [self.rpc("getTransaction", [s, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                               "commitment": "confirmed"}]) for s in oldest]
        first = pool_first_txs(txs, st["addr"], oldest)
        out["first_txs"] = first
        out["pool_txs_seen"] = len(sigs)
        mig = next((t for t in first if t["migration"] and not t["err"]), None)
        out["migrator"] = mig["payer"] if mig else None
        out["mig_slot"] = mig["slot"] if mig else None
        out["mig_sig"] = mig.get("sig") if mig else None
        out["mig_tx_curve_buy"] = mig.get("curve_buy_in_tx") if mig else None
        if mig and mig.get("sig"):
            try:
                out.update(slot_position(self.rpc, info["curve"], mig["sig"], mig["slot"]))
            except Exception as e:     # noqa: BLE001
                out["slotpos_error"] = repr(e)[:160]
        big = next((t for t in first if not t["migration"] and not t["err"] and (t["sol_in"] or 0) > 0), None)
        out["first_buy_slot"] = big["slot"] if big else None
        buys = [t["sol_in"] for t in first if not t["migration"] and not t["err"]]
        out["first_buy_after_sol"] = buys[0] if buys else None
        # 12-17 dry bias: a big first buy in the migration's own slot (rides the completer's bundle, 98/121 in the
        # study) would likely not happen if WE complete; flag it and price the bag on the opening reserves too
        out["big_buy_rode"] = bool(big and mig and big["slot"] == mig["slot"] and (big["sol_in"] or 0) >= BIG_BUY_SOL)
        if tokens and mig and mig.get("open_base") and mig.get("open_quote"):
            ov = cp.amount_out(int(tokens), mig["open_base"], mig["open_quote"], st["fee_bps"]) / 1e9
            out["open_value_sol"] = round(ov, 6)
            if sol_spent:
                out["open_net_pct"] = round(100 * (ov - sol_spent) / sol_spent, 2)
        return out

    # -- 12-23 per-coin block list (Jerome: 'block a potential trade on the dashboard') -----------------------------
    def _block_why(self, rec, info=None):
        """Skip reason if this curve / mint is on the block list (in memory, grad_blocks.Watcher), else None.
        Checked only before BUYS (ride WS + shred triggers, right before the send, bundle tester); sells never."""
        w = getattr(self, "blocks", None)
        if w is None:
            return None
        keys = [rec.get("curve"), rec.get("mint")]
        if info:
            keys += [info.get("curve"), info.get("mint")]
        e = w.hit(*keys)
        if not e:
            return None
        rec["blocked"] = {"key": e.get("key"), "by": e.get("by"), "t": e.get("t")}
        self.sn["blocked_skip"] = self.sn.get("blocked_skip", 0) + 1
        return "blocked by Jerome (%s)" % (e.get("by") or "block list")

    def _block_gate(self, curve, fkey, rec, info):
        """True = blocked: the fired key is released (an Unblock lets the next push fire) and one skip row is
        written per curve per block (every later push would write another)."""
        why = self._block_why(rec, info)
        if not why:
            return False
        self.fired.pop((curve, fkey), None)
        seen = self.__dict__.setdefault("_block_logged", set())
        tag = (curve, (rec.get("blocked") or {}).get("t"))
        if tag not in seen:
            seen.add(tag)
            self.log("[garm] BLOCKED %s %s: %s, no buy" % (curve[:8], (info.get("mint") or "")[:8], why))
            self._skip(rec, why)
        return True

    # -- armed --------------------------------------------------------------------------------------------------
    def _armed_block(self, rec, need_sol):
        if os.path.exists(self.halt_path):
            return "halt file"
        if self.trades >= self.max_trades:
            return "max trades reached"
        if self.split:
            if not self.recent_bh:
                return "no recent blockhash"
        elif self.nonce_bh is None:
            return "no nonce"
        if self.start_bal - (self._last_bal or 0) >= self.max_loss_sol * 1e9:
            return "max loss reached"
        if (self._last_bal or 0) < need_sol * 1e9:
            return "wallet %.4f SOL < needed %.4f" % ((self._last_bal or 0) / 1e9, need_sol)
        if not self.busy.acquire(blocking=False):
            return "busy (a trade is open)"
        return None

    def _trade(self, mode, info, rec, variants):
        try:
            self._bal_epoch += 1
            bal0, flow0 = self._last_bal, self._crew_flow
            sent = []
            t_send = self.clock()
            for v in variants:
                if v.get("bundle"):
                    self._send_bundle(v, sent.append)
                else:
                    v["route_obj"].send(v["raw"], sent.append)
            self.trades += 1
            rec.update({"kind": "garm_trade", "bal_before": bal0,
                        "ms_signed_to_sent": round(1000 * (self.clock() - t_send), 1),
                        "variants": [{k: v[k] for k in ("route", "sig", "tip_sol", "sigs") if k in v}
                                     for v in variants]})
            landed = self._await_land(variants)
            if landed is None and any(v.get("no_nonce") for v in variants):
                # a blockhash tx can still land until the hash expires (~60-90 s); the nonce kill below can't stop
                # it, so keep watching until then and trade it normally if it lands late
                self._lw_push(NO_NONCE_WAIT_S)
                try:
                    landed = self._await_land(variants, poll=0.5)
                finally:
                    self._lw_pop()
                rec["no_nonce_waited"] = True
            rec["send_results"] = list(sent)
            prog = info["prog"]
            tok_acct = cp.ata(self.b.me, prog, info["mint"])
            if landed is None:
                rec["landed"] = None
                if not all(v.get("no_nonce") for v in variants):
                    rec["nonce_kill"] = cp.CreationProbe._kill_nonce(self)
            else:
                rec.update({"landed_route": landed["route"], "landed_sig": landed["sig"],
                            "landed_slot": landed["slot"], "landed_err": landed["err"]})
                if not landed["err"]:
                    lv = next((v for v in variants if v["sig"] == landed["sig"]), {})
                    rec["crank"] = self._crank_result(lv.get("crank_sig") or landed["sig"])
            if self._token_balance(tok_acct):
                self.sleep(max(0.0, self.hold_s - (self.clock() - t_send)))
                rec["sell"] = self._sell(info["st"], tok_acct, None)
            rec["close"] = self._close_token(tok_acct, prog)
            self.sleep(1.0)
            self._settle_trade(rec, bal0, flow0)
            try:
                rec["pool"] = info["acc"]["pool"]
                rec["after"] = self.pool_report(info, None, None)
            except Exception as e:  # noqa: BLE001
                rec["after_error"] = repr(e)[:160]
            try:
                self.refresh_nonce()
            except Exception as e:  # noqa: BLE001
                rec["nonce_refresh_error"] = repr(e)[:160]
            self.write(rec)
            self.log("[garm] TRADE %s %s landed %s crank %s net %+.4f SOL" % (
                mode, (info.get("mint") or "")[:8], rec.get("landed_route"), (rec.get("crank") or {}).get("won"),
                rec["true_net_sol"]))
        except Exception as e:      # noqa: BLE001
            rec["error"] = repr(e)[:300]
            self.write(rec)
        finally:
            self._bal_epoch += 1
            self.busy.release()

    # -- ride (armed) -------------------------------------------------------------------------------------------
    def _ride_buy_send(self, v, done, stop, until_slot=None):
        """Curve / pool buy to staked RPC + Sender (no Jito: Jerome 12-17), queued on every route's lane AT ONCE
        (12-21: was staked, wait for its reply, then Sender), resent every 50 ms until it lands or
        RIDE_BUY_RESEND_S. done() gets each route's first reply (route, ms = HTTP round trip, q_ms = queue wait).
        until_slot (12-23 crew): no resend on any route once the shred feed's slot passes it."""
        lanes = self._lanes()
        tpu = getattr(self, "_tpu", None)
        if tpu is not None:                 # 12-22 Jerome: direct QUIC to the current + next leader, first of all
            t = self.clock()
            try:
                info = tpu.send(v["raw"])
                info.update({"route": "tpu", "ms": round(1000 * (self.clock() - t), 2)})
            except Exception as e:  # noqa: BLE001
                info = {"route": "tpu", "error": repr(e)[:160]}
            if done:
                done(info)
        for ln in lanes:
            ln.send(v["raw"], done)

        def loop():
            t0, n = self.clock(), 0
            while not stop.is_set() and self.clock() - t0 < RIDE_BUY_RESEND_S:
                self.sleep(0.05)
                n += 1
                if until_slot and (getattr(self, "shred_slot_hi", 0) or 0) > until_slot:
                    return
                if tpu is not None and n % 2 == 0:     # leaders roll every 4 slots: resend there every 100 ms
                    try:
                        tpu.send(v["raw"])
                    except Exception:  # noqa: BLE001
                        pass
                for ln in lanes:
                    ln.send(v["raw"])
        threading.Thread(target=loop, daemon=True).start()

    def _lanes(self):
        """Per-route send lanes (staked + Sender), made once."""
        ls = getattr(self, "_send_lanes", None)
        if ls is None:
            with _LANES_LOCK:
                ls = getattr(self, "_send_lanes", None)
                if ls is None:
                    fake = None if isinstance(self.http, cp.Http) else self.http.post    # tests: their fake Http
                    ls = [Lane("staked", self.rpc_url, _env("GRAD_WARM_STAKED_S", WARM_STAKED_S, float), poster=fake)]
                    # 12-26 free plan (1 sendTransaction/s): GRAD_STAKED_RESEND_GAP_S spaces staked RESENDS (first
                    # sends always go); Sender keeps its own 0.25 s gap
                    ls[0].min_gap_s = getattr(self, "staked_resend_gap_s", 0.0) or 0.0
                    if self.sender_swqos_url:
                        ls.append(Lane("sender", self.sender_swqos_url, _env("GRAD_WARM_SENDER_S", WARM_SENDER_S, float),
                                       poster=fake))
                    self._send_lanes = ls
        return ls

    def _jito_route(self):
        return next((r for r in self.routes if r.mode == "bundle"), None)

    def _ride_sell_tx(self, info, qty, micro, jr, n, on_curve=False):
        """Whole-bag sell (min_out 1: we bail at any price) with a Sender tip and a Jito tip in the SAME tx, so one
        signature goes everywhere and only one sell can land. on_curve: pump sell_v2 back into the bonding curve
        (our buy landed but did not complete it), else the pool sell."""
        st = info["st"]
        if on_curve:
            acc = info["acc"]
            ixs = self.b.budget(micro, self.cu_curve) + [gc.curve_sell_v2_ix(
                acc["base_mint"], self.b.me, info["creator"], info.get("fee_recipient") or self.pump_g["fee_recipient"],
                self._buyback(info), qty, 1, base_prog=acc["base_token_program"])]
        else:
            ixs = self.b.sell_ixs(st, qty, micro, None)
        if self.sender_swqos_url:
            ixs.append(self.b.tip_ix(cp._pick(cp.SENDER_TIPS, st["addr"] + str(n)), RIDE_SENDER_TIP))
        jtip = jr.tip(st["addr"] + "sell" + str(n)) if jr else None
        if jtip:
            ixs.append(self.b.tip_ix(jtip[0], jtip[1]))
        raw, sig, _ = gc.compile_tx(self.b.kp, ixs, self.latest_blockhash(), [self.alt] if self.alt else [],
                                    static_tips=True)
        return raw, sig

    def _ride_crank_tx(self, info, micro):
        raw, sig, _ = gc.compile_tx(self.b.kp, self.b.budget(micro, self.cu_crank) + [gc.migrate_ix(info["acc"])],
                                    self.latest_blockhash(), [self.alt] if self.alt else [])
        return raw, sig

    def _ride_landed(self, tries):
        try:
            ss = self._statuses([t["sig"] for t in tries])
        except Exception:          # noqa: BLE001
            return None
        return next(((t, s) for t, s in zip(tries, ss) if s and not s.get("err")), None)

    def _ride_sell(self, info, tok_acct, self_crank=False, on_curve=False, qty0=None):
        """Sell the whole bag. self_crank: ONE Jito bundle [MigrateV2 tx, sell tx + tips] rebuilt each new slot (the
        sell can't go out alone before the pool exists: a failed landing of that signature would kill the bundle),
        until it lands or the pool shows up (a bot migrated meanwhile) or GRAD_RIDE_CRANK_MAX_S. Then the fan-out:
        newest sell resent every 50 ms to staked RPC + Sender, a fresh sell at 2x fee (cap 8x) each new slot, each
        fresh one also to Jito, until the balance reads 0 or GRAD_RIDE_SELL_MAX_S."""
        # Jerome 12-17: Jito on the self-migrate bundle and the post-migration sell; the curve bail sell is
        # staked + Sender only
        jr = None if on_curve else self._jito_route()
        out = {"self_crank": self_crank, "on_curve": on_curve, "tries": [], "send_slot": self.slot_now()}
        pool = info["acc"]["pool"]
        mult, n = 1, 0
        if self_crank:
            t0, last_slot, cur = self.clock(), None, None
            while self.clock() - t0 < self.ride_crank_max_s:
                slot = self.slot_now()
                # Jito's default limit is ~1 request/s per IP: one bundle per ~1 s, not per slot
                if cur is None or (slot != last_slot and self.clock() - cur["t"] >= RIDE_JITO_GAP_S):
                    qty = self._token_balance(tok_acct)
                    if not qty:
                        break
                    micro = self.micro * mult
                    craw, csig = self._ride_crank_tx(info, micro)
                    raw, sig = self._ride_sell_tx(info, qty, micro, jr, n)
                    n += 1
                    cur = {"raw": raw, "sig": sig, "t": self.clock()}
                    out["tries"].append({"sig": sig, "crank_sig": csig, "qty": qty, "micro": micro, "slot": slot,
                                         "route": "bundle"})
                    if jr:
                        self._send_bundle({"route_obj": jr, "raws": [craw, raw]}, out.setdefault("bundle_sends", []).append)
                    mult, last_slot = min(mult * 2, 8), slot
                self.sleep(0.1)
                hit = self._ride_landed(out["tries"])
                if hit:
                    out.update({"sell_sig": hit[0]["sig"], "sell_slot": hit[1].get("slot"), "crank_sig": hit[0]["crank_sig"],
                                "sold_by": "self_crank_bundle"})
                    return out
                try:
                    if self.account(pool, "processed") is not None:
                        out["pool_seen_during_crank"] = True
                        break
                except Exception:  # noqa: BLE001
                    pass
        t0, last_slot, cur = self.clock(), None, None
        while self.clock() - t0 < self.ride_sell_max_s:
            slot = self.slot_now()
            fresh = False
            if cur is None or (slot is not None and slot != last_slot and self.clock() - cur["t"] >= gp.SLOT_S * 0.75):
                # 12-23: the bail passes the bag it just read at our landing slot (no extra read before the first sell)
                qty = qty0 if (cur is None and qty0) else self._token_balance(tok_acct)
                if not qty:
                    if cur is None:
                        self.sleep(0.1)
                        qty = self._token_balance(tok_acct)
                    if not qty:
                        break
                micro = self.micro * mult
                raw, sig = self._ride_sell_tx(info, qty, micro, jr, n, on_curve=on_curve)
                n += 1
                cur = {"raw": raw, "sig": sig, "t": self.clock()}
                out["tries"].append({"sig": sig, "qty": qty, "micro": micro, "slot": slot, "route": "fanout",
                                     "t": round(self.clock(), 3)})
                fresh = True
                if jr and self.clock() - out.get("_jito_t", -9.0) >= RIDE_JITO_GAP_S:
                    jr.send(raw, None)
                    out["_jito_t"] = self.clock()
                    out["jito_sends"] = out.get("jito_sends", 0) + 1
                mult, last_slot = min(mult * 2, 8), slot
            for ln in self._lanes():       # 12-21: all routes at once on their warm lanes
                ln.send(cur["raw"])
            if "t_first_send" not in out:
                # real chain slot from the shred feed (slot_now() is the 0.4 s pseudo clock)
                out["t_first_send"] = round(self.clock(), 3)
                out["send_slot_real"] = getattr(self, "shred_slot_hi", 0) or None
            self.sleep(0.05)
            hit = self._ride_landed(out["tries"])
            if hit:
                out.update({"sell_sig": hit[0]["sig"], "sell_slot": hit[1].get("slot"),
                            "sold_by": "curve_sell" if on_curve else "fanout", "t_landed_seen": round(self.clock(), 3)})
                out.pop("_jito_t", None)
                return out
            if on_curve and fresh and len(out["tries"]) > 1:
                # 12-23: the curve completed while our curve sell was in flight -> every curve sell fails (fee only):
                # stop resending, the caller rides on with the usual exits
                try:
                    if self.curve_seen(info["curve"]).get("complete"):
                        out["curve_completed_during_sell"] = True
                        break
                except Exception:  # noqa: BLE001
                    pass
        if out["tries"]:
            # 12-17 Jerome's DHXQW3xD bail: the loop stops as soon as the balance reads 0, which can be before the
            # status of the landed sell is visible ('sold None' with the bag gone): look once more before giving up
            self.sleep(0.4)
            hit = self._ride_landed(out["tries"])
            if hit:
                out.update({"sell_sig": hit[0]["sig"], "sell_slot": hit[1].get("slot"),
                            "sold_by": "curve_sell" if on_curve else "fanout"})
                out.pop("_jito_t", None)
                return out
            if not self._token_balance(tok_acct):
                out["sold_by"] = "balance_0 (status unseen)"
        out.setdefault("sell_sig", None)
        out.setdefault("sell_slot", None)
        out.pop("_jito_t", None)
        return out

    def _bag_left_check(self, info, rec, tok_acct, tag):
        """12-23 Jerome's 7B3xKjBM: 'BAG LEFT 5.5e12 tokens' was logged and the bag was gone a few minutes later (a
        sell sent before the loop gave up landed late), and '0 tokens unsold' lines came from two separate reads.
        Now: one read; if tokens are left, re-read for GRAD_BAG_LEFT_WAIT_S (a late landing of any sell try is
        booked in rec['late_sell'] and the trade settles after it, so its proceeds count); still left -> one more
        full sell (pool if the curve is complete, else the curve), then 'BAG LEFT' only with a real balance."""
        m8 = (info.get("mint") or "")[:8]
        left = self._token_balance(tok_acct)
        if not left:
            return 0
        tries = list(((rec.get("sell") or {}).get("tries")) or [])
        t0, n = self.clock(), 1
        while left and self.clock() - t0 < self.bag_left_wait_s:
            self.sleep(0.5)
            left = self._token_balance(tok_acct)
            n += 1
        if not left:
            hit = self._ride_landed(tries) if tries else None
            rec["late_sell"] = {"sell_sig": hit[0]["sig"] if hit else None, "sell_slot": hit[1].get("slot") if hit
                                else None, "after_s": round(self.clock() - t0, 2), "reads": n}
            self.log("[garm] %s %s a sell landed late (bag gone after %.1f s): booked in this trade" % (
                tag, m8, rec["late_sell"]["after_s"]))
            return 0
        try:
            on_curve = not self.curve_seen(info["curve"]).get("complete")
        except Exception:  # noqa: BLE001
            on_curve = False
        self.log("[garm] %s %s %s tokens still held after %.0f s: selling again (%s)" % (
            tag, m8, left, self.bag_left_wait_s, "curve" if on_curve else "pool"))
        rec["sell_retry"] = self._ride_sell(info, tok_acct, on_curve=on_curve)
        left = self._token_balance(tok_acct)
        t1 = self.clock()
        while left and self.clock() - t1 < 3.0:
            self.sleep(0.5)
            left = self._token_balance(tok_acct)
        if left:
            rec["bag_left"] = left
            self.log("[garm] %s BAG LEFT %s: %s tokens unsold after a second sell (grad_arm.py sellbag %s)" % (
                tag, m8, left, info.get("mint")))
        return left

    def _ride_bag_landed(self, tok_acct, landed, rec):
        """12-18 Jerome's H7Y2KbTN: the buy landed (status seen) but ONE balance read right after said 0 (the RPC node
        that answered was behind, or the read errored and _token_balance returns 0), so the trade was booked as 'no
        bag' and never sold (-0.137 SOL). A landed buy with no error now polls the balance for up to
        GRAD_RIDE_BAG_WAIT_S before deciding there is no bag."""
        tokens = self._token_balance(tok_acct)
        if tokens or landed is None or landed.get("err"):
            return tokens
        t0, n = self.clock(), 1
        while not tokens and self.clock() - t0 < self.ride_bag_wait_s:
            self.sleep(0.15)
            tokens = self._token_balance(tok_acct)
            n += 1
        rec["bag_reads"] = n
        rec["bag_wait_s"] = round(self.clock() - t0, 3)
        if not tokens:
            self.log("[garm] RIDE %s buy landed (no error) but the bag still reads 0 after %.1f s, %d reads" % (
                (rec.get("mint") or "")[:8], self.ride_bag_wait_s, n))
        elif n > 1:
            self.log("[garm] RIDE %s bag showed after %d balance reads (%.2f s)" % (
                (rec.get("mint") or "")[:8], n, rec["bag_wait_s"]))
        return tokens

    def _trade_ride(self, mode, info, rec, variants):
        """12-17 Jerome armed ride: our curve tx (completing buy + Jito tip) as a Jito bundle; once it lands holders
        are frozen; sell the moment a bot migrates; no migration within GRAD_RIDE_WAIT_S -> crank + sell bundle."""
        try:
            self._bal_epoch += 1
            bal0, flow0 = self._last_bal, self._crew_flow
            sent = []
            t_send = self.clock()
            landed_ev = threading.Event()
            self._ride_buy_send(variants[0], sent.append, landed_ev)
            self.trades += 1
            rec.update({"kind": "garm_trade", "ride": True, "bal_before": bal0, "wait_s": self.ride_wait_s,
                        "variants": [{k: v[k] for k in ("route", "sig", "tip_sol", "sigs") if k in v} for v in variants]})
            landed = self._await_land(variants)
            if landed is None:
                self._lw_push(NO_NONCE_WAIT_S)
                try:
                    landed = self._await_land(variants, poll=0.5)
                finally:
                    self._lw_pop()
                rec["no_nonce_waited"] = True
            landed_ev.set()
            rec["send_results"] = list(sent)
            prog = info["prog"]
            tok_acct = cp.ata(self.b.me, prog, info["mint"])
            if landed is not None:
                rec.update({"landed_route": landed["route"], "landed_sig": landed["sig"],
                            "landed_slot": landed["slot"], "landed_err": landed["err"]})
            else:
                rec["landed"] = None
            fast = None
            if (self.ride_fast_bail and self.ride_open_wait_s <= 0 and landed is not None and not landed.get("err")
                    and landed.get("slot")):
                fast = self._ride_fast_read(info, tok_acct, landed["slot"])
                rec["fast_read"] = {k: fast.get(k) for k in ("slot", "complete", "rt", "tokens", "reads", "ms",
                                                              "error", "timeout") if fast.get(k) is not None}
            fast_bail = bool(fast and fast.get("complete") is False and fast.get("tokens"))
            if fast_bail:
                tokens = fast["tokens"]
            else:
                tokens = self._ride_bag_landed(tok_acct, landed, rec)
            rec["tokens"] = tokens
            if not tokens:
                # 12-17 Jerome's live run: ride trades that land with no bag (e.g. 6002: the shred buy we predicted
                # on hadn't landed ahead of ours; ~0.0005 SOL) don't use up GRAD_MAX_TRADES (the loss cap counts them)
                self.trades -= 1
                rec["trade_counted"] = False
                if rec.get("trigger") == "shred":
                    # 12-20: a shred fire whose predicted buy didn't land ahead of ours fails (6002, fee only):
                    # release the key so the real completion (WS push or a later shred buy) can still fire
                    self.fired.pop((info["curve"], "ride"), None)
                    rec["fired_key_released"] = True
                if landed is not None and landed.get("err"):
                    # 12-21 Jerome (busy skips 1-2 s after each 6002): a reverted buy leaves no bag and no token
                    # account. Book it at once and free the lock (finally): no close tx (it failed on a missing
                    # account and cost ~0.000065 SOL), no 1 s sleep, no after-trade read.
                    rec["close"] = {"skipped": "buy reverted"}
                    rec["fast_release"] = True
                    self._settle_trade(rec, bal0, flow0)
                    self.write(rec)
                    self.log("[garm] TRADE ride %s buy reverted (%s): fee only, net %+.4f SOL, lock freed" % (
                        (info.get("mint") or "")[:8], json.dumps(landed.get("err"))[:60], rec["true_net_sol"]))
                    return
            if tokens:
                t_land = self.clock()
                if fast_bail:
                    # 12-23: decided from the read at our landing slot; cost is read from our buy tx after the sell
                    cab = {k: fast[k] for k in ("slot", "complete", "rq", "rt", "fast")}
                else:
                    rec["cost_lam"] = self._ride_cost(bal0, tok_acct, flow0)
                    cab = self._ride_curve_after(info, rec.get("landed_slot"))
                rec["curve_after_buy"] = cab
                if cab.get("complete") is False and self.ride_open_wait_s > 0:
                    # 12-20 GRAD_RIDE_OPEN_WAIT_S: a cap-sized shred buy can leave the curve open when the shred buy
                    # it fired on never landed: wait that long for someone to complete it before bailing
                    t_w = self.clock()
                    while self.clock() - t_w < self.ride_open_wait_s:
                        self.sleep(0.4)
                        c2 = self._ride_curve_after(info, None)
                        if c2.get("complete"):
                            cab = dict(c2, completed_after_wait_s=round(self.clock() - t_w, 2))
                            rec["curve_after_buy"] = cab
                            break
                    rec["open_wait_s"] = round(self.clock() - t_w, 2)
                if cab.get("complete") is False:
                    # Jerome 12-17: our buy landed but did not complete the curve -> bail at once, sell back into it
                    rec["exit"] = "curve_not_complete"
                    self.log("[garm] RIDE %s curve NOT complete after our buy (%s tokens left): selling back on the curve" % (
                        (info.get("mint") or "")[:8], cab.get("rt")))
                    rec["sell"] = self._ride_sell(info, tok_acct, on_curve=True, qty0=tokens if fast_bail else None)
                    rec["bail"] = bail_timing(landed, rec["sell"], t_land, fast_bail)
                    self.log("[garm] RIDE %s bail: sell sent %s ms after landing seen (land slot %s, sell sent slot %s, "
                             "sell landed slot %s = +%s slots)" % (
                                 (info.get("mint") or "")[:8], rec["bail"].get("ms_seen_to_send"),
                                 rec["bail"].get("land_slot"), rec["bail"].get("send_slot"),
                                 rec["bail"].get("sell_slot"), rec["bail"].get("slots_land_to_sell")))
                    if fast_bail and landed:
                        d = self._crew_tx_delta(landed["sig"], 10.0)
                        if d is not None:
                            rec["cost_lam"] = -int(d) - int(fast.get("rent") or 0)
                        if not rec.get("cost_lam"):
                            rec["cost_lam"] = self._ride_cost(bal0, tok_acct, flow0) if self._token_balance(tok_acct) else None
                    if rec.get("trigger") == "shred" and rec.get("exit") == "curve_not_complete":
                        # 12-20: the shred buy we fired on never landed and we bailed: no more shred fires on this
                        # curve (FDNzW9nZ fired twice in 40 s), but the WS push can still fire the real completion
                        self.shred_off.add(info["curve"])
                        self.fired.pop((info["curve"], "ride"), None)
                        rec["fired_key_released"] = "ws_only"
                    if self._token_balance(tok_acct) and self._ride_curve_after(info, None).get("complete"):
                        # someone completed the curve before our curve sell landed: holders frozen -> ride on
                        rec["curve_completed_meanwhile"] = True
                        rec["curve_sell"] = rec.pop("sell")
                        rec.pop("exit", None)
                        self._ride_hold_and_sell(info, rec, tok_acct, t_land)
                    if rec.get("exit") == "curve_not_complete":
                        # 12-29 Jerome ('one completed proper trade as a limit; no bags and curve not completes
                        # keep going'): a sell-back doesn't use up GRAD_MAX_TRADES (the loss cap still counts it)
                        self.trades -= 1
                        rec["trade_counted"] = False
                else:
                    self._ride_hold_and_sell(info, rec, tok_acct, t_land)
                self._bag_left_check(info, rec, tok_acct, "RIDE")
            rec["close"] = self._close_token(tok_acct, prog)
            self.sleep(1.0)
            self._settle_trade(rec, bal0, flow0)
            self.write(rec)
            self.log("[garm] TRADE ride %s landed %s exit %s sold %s net %+.4f SOL" % (
                (info.get("mint") or "")[:8], rec.get("landed_route"), rec.get("exit"),
                (rec.get("sell") or {}).get("sold_by"), rec["true_net_sol"]))
            threading.Thread(target=self._ride_after_trade, args=(info, rec), daemon=True).start()
        except Exception as e:      # noqa: BLE001
            rec["error"] = repr(e)[:300]
            self.log("[garm] RIDE TRADE ERROR %s: %s" % ((info.get("mint") or "")[:8], rec["error"][:200]))
            if self.fire:       # 12-26: never leave a bag because one read failed
                try:
                    self._rescue_bag(info, rec, cp.ata(self.b.me, info["prog"], info["mint"]))
                except Exception as e2:  # noqa: BLE001
                    rec["rescue_error"] = repr(e2)[:200]
                try:
                    self._settle_trade(rec, bal0, flow0)
                except Exception as e2:  # noqa: BLE001
                    rec["settle_error"] = repr(e2)[:200]
            self.write(rec)
        finally:
            self._bal_epoch += 1
            self.busy.release()

    def _rescue_bag(self, info, rec, tok_acct):
        """12-26: a ride trade raised (e.g. an RPC 429 left after retries) while we may hold its bag. Keep trying
        to sell it for up to rescue_s: read the balance; 0 -> done; curve open -> sell on the curve; curve complete
        and the pool exists -> sell on the pool; complete but no pool yet -> wait for the bot's migration. Every
        step is caught, so the loop itself never raises. Holds the trade lock meanwhile (one trade at a time)."""
        m8 = (info.get("mint") or "")[:8]
        t0, n, last = self.clock(), 0, None
        limit = getattr(self, "rescue_s", RESCUE_S)
        while self.clock() - t0 < limit:
            n += 1
            try:
                left = self._token_balance(tok_acct)
                if not left:
                    rec["rescue"] = {"ok": True, "tries": n, "s": round(self.clock() - t0, 1), "last": last}
                    if n > 1:
                        self.log("[garm] RIDE RESCUE %s: bag sold after %d tries" % (m8, n))
                    return True
                complete = bool(self.curve_seen(info["curve"]).get("complete"))
                pool = (info.get("acc") or {}).get("pool")
                if complete and (not pool or self.account(pool, "confirmed") is None):
                    last = "curve complete, pool not created yet"
                else:
                    self.log("[garm] RIDE RESCUE %s: %s tokens held, selling on the %s (try %d)" % (
                        m8, left, "pool" if complete else "curve", n))
                    rec.setdefault("rescue_sells", []).append(self._ride_sell(info, tok_acct, on_curve=not complete))
                    continue
            except Exception as e:  # noqa: BLE001
                last = repr(e)[:160]
            self.sleep(2.0)
        rec["rescue"] = {"ok": False, "tries": n, "s": round(self.clock() - t0, 1), "last": last}
        self.log("[garm] RIDE RESCUE %s: BAG LEFT after %.0f s (%s): sell it with grad_arm.py sellbag" % (
            m8, self.clock() - t0, last))
        return False

    # -- crew tester (12-21) ----------------------------------------------------------------------------------
    def _crew_note_buy(self, slot, m):
        """UDP thread: keep every forwarded curve buy of the last CREW_SLOTS_KEPT slots (curve, user, SOL)."""
        sol = (m.get("a0") if m.get("kind") == "sol" else m.get("a1")) or 0
        if m.get("k") == "touch":
            sol = 0
        self.slot_cb.setdefault(slot, []).append((m.get("curve"), m.get("user") or m.get("p") or "", sol / 1e9))
        if len(self.slot_cb) > CREW_SLOTS_KEPT + 4:
            for k in sorted(self.slot_cb)[:-CREW_SLOTS_KEPT]:
                self.slot_cb.pop(k, None)

    def crew_match(self, curve, slot):
        """Curve buys on this curve in the migration slot -> fields + match by GRAD_CREW_RULE:
        wallets = a crew wallet prefix (GRAD_CREW_WALLETS) bought, pattern = >= GRAD_CREW_MIN_BUYERS distinct
        wallets each buying >= GRAD_CREW_MIN_BUY_SOL in that slot; either / both."""
        buys = [b for b in self.slot_cb.get(slot, []) if b[0] == curve]
        users = {}
        for _, u, sol in buys:
            users[u] = users.get(u, 0.0) + sol
        big = [u for u, v in users.items() if v >= self.crew_min_buy_sol]
        hits = [u for u in users if any(u.startswith(w) for w in self.crew_wallets)]
        by_w, by_p = bool(hits), len(big) >= self.crew_min_buyers
        by_b = bool(buys)     # 'bundled': a forwarded curve buy / touch on this curve in the migration slot
        match = {"wallets": by_w, "pattern": by_p, "both": by_w and by_p, "bundled": by_b,
                 "either": by_w or by_p}.get(self.crew_rule, by_b)
        top = sorted(users.items(), key=lambda kv: -kv[1])[:8]
        return {"buys_in_slot": len(buys), "buy_sol_in_slot": round(sum(users.values()), 3),
                "big_buyers": len(big), "crew_hits": [h[:8] for h in hits], "by_wallets": by_w, "by_pattern": by_p,
                "bundled": by_b,
                "match": bool(match), "buyers": [[u[:8], round(v, 3)] for u, v in top]}, users

    def _crew_check(self, m, t):
        """One row per shred migration (first per curve): crew pattern or not; on a match buy GRAD_CREW_SOL on the
        new pool (armed: --fire + GRAD_CREW_FIRE=1, own trade / loss caps) or paper-trade it (GRAD_CREW_PAPER)."""
        curve, slot = m["curve"], m.get("s")
        if curve in self.crew_done:
            # 01-01: a later migration message for a curve already decided (log only, so a blocked real migration
            # shows in the rows; repeats inside grad_watch's window are only counted)
            self.sn["crew_mig_repeat"] = self.sn.get("crew_mig_repeat", 0) + 1
            pend = self.crew_flip_pend.get(curve)
            if pend is not None:          # 01-02: kept while a flip 'no' is checked (the real one may be among them)
                pend["later"].append(dict(m))
                del pend["later"][:-50]
            if m.get("r"):
                return
            self.write({"kind": "garm_crew_repeat", "curve": curve, "mint": m.get("mint"), "pool": m.get("pool"),
                        "slot": slot, "t": round(t, 3), "payer": (m.get("p") or "")[:8]})
            return
        waited = None
        if self.crew_wait_on:
            waited = self._crew_wait_check(curve, m, t)
            if waited is False:
                return
        self.crew_done.add(curve)
        t0 = self.clock()
        rec = {"kind": "garm_crew", "mode": "crew", "curve": curve, "mint": m.get("mint"), "pool": m.get("pool"),
               "slot": slot, "t": round(t, 3), "mig_payer": (m.get("p") or "")[:8], "mig_pos": m.get("n"),
               "mig_ms": m.get("ms"), "watched": curve in self.cstate, "rule": self.crew_rule, "armed": False}
        fields, users = self.crew_match(curve, slot)
        rec.update(fields)
        # 12-22 log only: was the curve already complete on a WS push BEFORE the migration slot? (the study's bundled
        # = completing buy in the migration slot; live 'bundled' = any curve buy there; rule unchanged)
        cs = self.cstate.get(curve)
        if cs is not None:
            rec["ws_slot"] = cs[0]
            rec["ws_complete_before_mig"] = bool(cs[1].get("complete")) and (cs[0] or 0) < (slot or 0)
            # 12-23: complete with its SOL already gone before this slot = migrated earlier (this is a retry
            # on an old pool)
            rec["ws_migrated_before"] = rec["ws_complete_before_mig"] and not cs[1].get("real_quote")
            if not cs[1].get("complete"):
                rec["ws_rem_sol"] = round(gc.complete_cost(cs[1], CURVE_FEE_BPS)["with_fee"] / 1e9, 4)
        rec["mig_payer_bought"] = (m.get("p") or "") in users
        # 01-01 log only: can the curve buys forwarded in this slot complete the curve? (a failed early migrate attempt
        # comes with no completing buy; shred buys may fail too, so True does not prove success)
        if rec.get("ws_rem_sol") is not None:
            rec["slot_buys_cover_rem"] = (rec.get("buy_sol_in_slot") or 0) >= 0.98 * rec["ws_rem_sol"]
        if self.crew_rearms.get(curve):
            rec["after_rearm"] = self.crew_rearms[curve]
        if waited:
            rec["waited"] = waited
        self.sn["crew_mig"] = self.sn.get("crew_mig", 0) + 1
        if not rec["match"]:
            rec["skip"] = "not bundled (no curve buy in the migration slot)" if self.crew_rule == "bundled" \
                else "no crew pattern"
            self.write(rec)
            return
        self.sn["crew_match"] = self.sn.get("crew_match", 0) + 1
        why = self._crew_gates(curve, rec, t)
        if why:
            rec["skip"] = why
            self.sn["crew_gate_skip"] = self.sn.get("crew_gate_skip", 0) + 1
            self.write(rec)
            if (rec.get("flip") or {}).get("yes") is False and self.crew_flip_rearm > 0 and m.get("pool"):
                self.crew_flip_pend[curve] = {"slot": slot, "later": [], "t": t}
                threading.Thread(target=self._crew_flip_recheck, args=(curve, dict(m)), daemon=True).start()
            return
        info = self.curves.get(curve)
        if info is None or "st" not in info:
            t_p = self.clock()
            info = self._prep(curve, self.account(curve) or b"")
            rec["ms_prep"] = round(1000 * (self.clock() - t_p), 1)
        if "st" not in info:
            rec["skip"] = "not tradable (mint %s, quote %s)" % (info.get("mint"), info.get("quote_mint"))
            self.write(rec)
            return
        rec["pool_match"] = info["acc"]["pool"] == m.get("pool")
        rec["shred_fire"] = bool(getattr(self, "crew_shred_fire", False))
        if rec["pool_match"] and not rec["shred_fire"]:
            why = self._crew_pool_check(info, rec)
            if why:
                rec["skip"] = why
                self.sn["crew_pool_skip"] = self.sn.get("crew_pool_skip", 0) + 1
                self.write(rec)
                return
        age = None
        if rec["pool_match"] and rec["shred_fire"]:
            # 12-23: shred fire has no pool read; refuse a pool that existed before this migration slot (a migrate
            # attempt on an old pool). The read runs while we sign and gets CREW_POOL_AGE_WAIT_S more after that.
            age = {}
            th = threading.Thread(target=self._crew_pool_age, args=(info["acc"]["pool"], slot, age), daemon=True)
            th.start()
        v, meta = self._crew_variant(info)
        rec.update(meta)
        rec["ms_signed"] = round(1000 * (self.clock() - t0), 1)
        if age is not None:
            th.join(CREW_POOL_AGE_WAIT_S)
            rec["pool_age"] = dict(age) if age else {"unread": "read not back in time"}
        armed = self.fire and self.crew_fire
        why = self._block_why(rec, info)      # 12-23 dashboard / box block list (paper still records it)
        if why:
            pass
        elif not armed:
            why = "dry (GRAD_CREW_FIRE 0 or no --fire)"
        elif self.crew_trades >= self.crew_max_trades:
            why = "crew max trades %d reached" % self.crew_max_trades
        elif self.crew_net_sol <= -self.crew_max_loss_sol:
            why = "crew max loss %.3f SOL reached (%.4f)" % (self.crew_max_loss_sol, self.crew_net_sol)
        elif not rec["pool_match"]:
            why = "pool mismatch (derived %s vs shred %s)" % (info["acc"]["pool"][:8], (m.get("pool") or "")[:8])
        elif rec.get("ws_migrated_before"):
            why = "pool older than this migration (curve already migrated at WS slot %s)" % rec.get("ws_slot")
        elif (rec.get("pool_age") or {}).get("older"):
            why = "pool older than this migration (exists at slot %s < migration slot %s)" % (
                rec["pool_age"].get("slot"), slot)
        else:
            why = self._crew_block(rec, meta["need_sol"] + meta["fee_sol"])
        self.log("[garm] CREW %s %s slot %s: curve buys %d (%.2f SOL), rts %s top10 %s, pool in %+.2f SOL, read "
                 "+%s slots, crew %s -> %s" % (
                     (m.get("mint") or "")[:8], "MATCH", slot, rec["buys_in_slot"], rec["buy_sol_in_slot"],
                     rec.get("rts"), rec.get("top10"), rec.get("pool_in_sol") or 0.0, rec.get("pool_read_lag"),
                     ",".join(rec["crew_hits"]) or "-", ("BUY %.3f SOL" % self.crew_sol) if not why else why))
        if why:
            rec["skip"] = why
            self.write(rec)
            if self.crew_paper:
                threading.Thread(target=self._crew_paper, args=(info, rec), daemon=True).start()
            return
        rec["armed"] = True
        threading.Thread(target=self._trade_crew, args=(info, rec, v), daemon=True).start()

    def _crew_wait_check(self, curve, m, t):
        """01-01 wait rule (crewfail: all 8 bundle no-bags fired on a FAILED early migrate attempt with the curve
        7.7-13.7 SOL from complete; crewrule replay: OLD 2 of 10, NEW 8 of 10, every recovered one in the real pool
        creation slot). A watched curve that is NOT complete and whose completing buy has not been seen in a slot at
        or before this attempt: don't decide (no crew_done), keep the attempt, fire on the first attempt at or after
        the completion. Unwatched or already complete curves: None (fire at once, as before). Returns False = wait,
        None = not a waited coin, dict = fire now after waiting."""
        slot = m.get("s")
        cs = self.cstate.get(curve)
        w = self.crew_wait.get(curve)
        if w is not None and t - w["t0"] > self.crew_wait_s:
            self.write({"kind": "garm_crew_wait", "curve": curve, "mint": m.get("mint"), "end": "timeout",
                        "first_slot": w["first"].get("s"), "attempts": w["n"], "t": round(t, 3)})
            self.crew_wait.pop(curve, None)
            w = None
        if cs is None or cs[1].get("complete"):
            if w is None:
                return None
        comp = self.crew_comp.get(curve)
        ok = comp is not None and isinstance(slot, int) and slot >= comp["slot"]
        if ok and cs is not None and not cs[1].get("complete") and comp["slot"] < (cs[0] or 0):
            ok = False           # a WS push newer than that completion still shows the curve open
        if not ok and cs is not None and cs[1].get("complete") and isinstance(slot, int) and slot >= (cs[0] or 0):
            ok = True            # WS says complete at or before this attempt
        if not ok:
            if w is None:
                w = {"first": m, "last": m, "n": 1, "t0": t, "t_last": t}
                self.crew_wait[curve] = w
                rec = {"kind": "garm_crew_wait", "curve": curve, "mint": m.get("mint"), "pool": m.get("pool"),
                       "slot": slot, "t": round(t, 3), "payer": (m.get("p") or "")[:8], "repeat": bool(m.get("r")),
                       "ws_slot": cs[0] if cs else None}
                if cs is not None and not cs[1].get("complete"):
                    rec["ws_rem_sol"] = round(gc.complete_cost(cs[1], CURVE_FEE_BPS)["with_fee"] / 1e9, 4)
                rec["why"] = "curve not complete, completing buy not seen yet: wait for the attempt after it"
                self.write(rec)
                self.log("[garm] CREW WAIT %s slot %s: curve %s SOL from complete, no completing buy seen: waiting "
                         "for the migration after it" % ((m.get("mint") or "")[:8], slot, rec.get("ws_rem_sol")))
            else:
                w["last"], w["t_last"] = m, t
                w["n"] += 1
            self.sn["crew_wait"] = self.sn.get("crew_wait", 0) + 1
            return False
        self.crew_wait.pop(curve, None)
        if w is None:
            return {"attempts": 0, "comp_slot": comp["slot"] if comp else (cs[0] if cs else None),
                    "comp_how": comp["how"] if comp else "ws push complete"}
        return {"attempts": w["n"], "first_slot": w["first"].get("s"), "slots": (slot - w["first"].get("s"))
                if isinstance(slot, int) and isinstance(w["first"].get("s"), int) else None,
                "s": round(t - w["t0"], 2), "comp_slot": comp["slot"] if comp else (cs[0] if cs else None),
                "comp_how": comp["how"] if comp else "ws push complete"}

    def _crew_comp_note(self, curve, st, m, t):
        """01-01: a forwarded top-level curve buy on a watched curve: does it (alone, or chained on the other
        forwarded buys since the last WS push) complete the curve? Chained buys may include failed ones, so this can
        fire early: the 3012 re-arm is the backup."""
        slot = m.get("s")
        ws_slot, c = st[0], st[1]
        old = self.crew_comp.get(curve)
        if old is not None and not c.get("complete") and (ws_slot or 0) > old["slot"]:
            self.crew_comp.pop(curve, None)      # a newer WS push still shows it open: that buy did not complete it
            old = None
        if not isinstance(slot, int) or old is not None:
            return
        if c.get("complete"):
            return self._crew_comp_seen(curve, ws_slot, "ws push complete", t)
        if isinstance(ws_slot, int) and slot <= ws_slot:
            return               # already inside the WS state (post-slot), which still shows the curve open
        cost = gc.complete_cost(c, CURVE_FEE_BPS)
        if m.get("kind") == "tok":
            covers = (m.get("a0") or 0) >= c["real_token"] and (m.get("a1") or 0) >= cost["lamports"]
        else:
            covers = (m.get("a0") or 0) >= cost["with_fee"]
        if covers:
            return self._crew_comp_seen(curve, slot, "shred buy covers the WS remainder", t)
        pr = self.crew_pred.get(curve)
        base = pr[1] if pr and pr[0] == ws_slot else c
        nxt = predict_after_buy(base, m.get("kind"), m.get("a0") or 0)
        self.crew_pred[curve] = (ws_slot, nxt)
        if len(self.crew_pred) > 2000:
            self.crew_pred = {k: v for k, v in self.crew_pred.items() if k in self.cstate}
        if nxt.get("complete") or gc.complete_cost(nxt, CURVE_FEE_BPS)["with_fee"] <= CREW_COMP_SOL * 1e9:
            return self._crew_comp_seen(curve, slot, "shred buys since the WS push add up to the remainder", t)

    def _crew_comp_seen(self, curve, slot, how, t):
        """Completion visible at this slot. A waiting attempt in the same slot or later (its shred came before the
        completing buy's) fires now."""
        if not isinstance(slot, int):
            return
        old = self.crew_comp.get(curve)
        if old is None or slot < old["slot"]:
            self.crew_comp[curve] = {"slot": slot, "how": how, "t": round(t, 3)}
            if len(self.crew_comp) > 5000:
                for k in sorted(self.crew_comp, key=lambda k: self.crew_comp[k]["t"])[:1000]:
                    self.crew_comp.pop(k, None)
        w = self.crew_wait.get(curve)
        if w is None or curve in self.crew_done:
            return
        last = w["last"]
        if isinstance(last.get("s"), int) and last["s"] >= self.crew_comp[curve]["slot"]:
            self.log("[garm] CREW %s completion seen in slot %s (%s): the waiting attempt of that slot fires" % (
                (last.get("mint") or "")[:8], slot, how))
            self._crew_check(dict(last, r=0), w["t_last"])

    def _crew_rearm(self, rec, landed):
        """01-01 (Jerome's no-bags: all 8 bundle 3012s name account 'pool', and the pool was created 12-482 slots
        AFTER our buy): the shred stream carries no execution result, so a migrate attempt that FAILED (sent before the
        curve could migrate) looks like the migration; _crew_check decides once per curve, so the real migration that
        grad_watch forwards later (after its FOLLOW_SLOTS 5 window) was never traded. A buy that lands with 3012 on
        the pool now frees the curve for the next forwarded migration (up to GRAD_CREW_REARM per curve; 0 = off)."""
        curve = rec.get("curve")
        if not curve or self.crew_rearm <= 0 or not crew_pool_missing((landed or {}).get("err")):
            return False
        n = self.crew_rearms.get(curve, 0)
        if n >= self.crew_rearm:
            rec["rearm"] = "limit %d reached" % self.crew_rearm
            return False
        self.crew_rearms[curve] = n + 1
        self.crew_done.discard(curve)
        with self._crew_cnt:      # 01-01: no bag came of it, so the real migration of this coin may take a slot
            m = rec.get("mint")
            if m and self.crew_bags.get(m) is not None:
                self.crew_bags.pop(m, None)
                rec["_bag_freed"] = True
        rec["rearm"] = n + 1
        self.log("[garm] CREW %s buy hit 3012 (pool not created: that migrate attempt failed): re-armed for the next "
                 "migration of this curve (%d/%d)" % ((rec.get("mint") or "")[:8], n + 1, self.crew_rearm))
        return True

    def _crew_fill_view(self, info, rec, landed, tokens):
        """12-23 live crew fill: entry lag (landing slot - migration slot), pool SOL in (quote + boost - 85.005)
        read at our landing slot, and our tokens vs the lag-0 seed price (exp_tokens = what paper entered at)."""
        try:
            st = self._ride_tp_read(info, (landed or {}).get("slot"))
            if st.get("quote") is not None:
                rec["fill_pool_in_sol"] = round((st["quote"] + (st.get("vq") or 0)) / 1e9 - POOL_OPEN_SOL, 3)
                rec["fill_read_slot"] = st.get("slot")
        except Exception as e:  # noqa: BLE001
            rec["fill_pool_error"] = repr(e)[:120]
        if rec.get("exp_tokens") and tokens:
            rec["fill_vs_lag0_pct"] = round(100.0 * (float(tokens) / float(rec["exp_tokens"]) - 1.0), 2)
        self.log("[garm] CREW FILL %s lag %s slots, pool in %s SOL, tokens vs lag-0 price %s%%" % (
            (info.get("mint") or "")[:8], rec.get("land_slots_after_mig"), rec.get("fill_pool_in_sol"),
            rec.get("fill_vs_lag0_pct")))

    @rpc_lo
    def _crew_flip_recheck(self, curve, m):
        """01-02 (Jerome: after a flip 'no', if that migration failed and the real one comes later, 'absolutely, go
        again'): CREW_FLIP_CHECK_S after the attempt, read the pool's transactions. No successful tx = that attempt
        failed -> free the coin (the next attempt decides again, with a new flip if still borderline). Pool created in
        a LATER slot than the skipped attempt = the real migration already came while the coin was held -> free it
        and hand the newest attempt seen at or after that slot back to the main loop. Created in the skipped
        attempt's slot = that was the migration: final."""
        slot, pool = m.get("s"), m.get("pool")
        row = {"kind": "garm_crew_flip_check", "curve": curve, "mint": m.get("mint"), "pool": pool, "slot": slot}
        try:
            self.sleep(self.crew_flip_check_s)
            sigs = self.rpc("getSignaturesForAddress", [pool, {"limit": 1000, "commitment": "confirmed"}]) or []
            ok = [x.get("slot") for x in sigs if not x.get("err") and x.get("slot") is not None]
            created = min(ok) if ok else None
            row.update({"pool_txs": len(sigs), "pool_created_slot": created, "page_full": len(sigs) >= 1000})
            if created is not None and (len(sigs) >= 1000 or not isinstance(slot, int) or created <= slot):
                row["result"] = "migrated on the skipped attempt: final" if len(sigs) < 1000 else \
                    "pool busy (1000+ txs): final"
                return
            n = self.crew_flip_rearms.get(curve, 0)
            if n >= self.crew_flip_rearm:
                row["result"] = "flip re-arm limit %d reached" % self.crew_flip_rearm
                return
            self.crew_flip_rearms[curve] = n + 1
            pend = self.crew_flip_pend.get(curve) or {"later": []}
            self.crew_done.discard(curve)
            later = [x for x in pend["later"] if isinstance(x.get("s"), int) and isinstance(slot, int) and x["s"] > slot
                     and (created is None or x["s"] >= created)]
            k = "%d/%d" % (n + 1, self.crew_flip_rearm)
            row["result"] = ("no pool yet: that attempt failed, coin freed (%s)" % k) if created is None else \
                ("pool created later (slot %s): coin freed (%s), real attempt re-checked" % (created, k))
            self.log("[garm] CREW %s flip 'no' on slot %s: %s" % ((m.get("mint") or "")[:8], slot, row["result"]))
            if created is not None and later:
                nxt = max(later, key=lambda x: x["s"]) if not [x for x in later if x["s"] == created] else \
                    [x for x in later if x["s"] == created][0]
                row["refire_slot"] = nxt["s"]
                self.q.put((self.clock(), {"shred": dict(nxt, r=0)}))
        except Exception as e:  # noqa: BLE001
            row["error"] = repr(e)[:200]
        finally:
            self.crew_flip_pend.pop(curve, None)
            self.write(row)

    def _crew_pool_age(self, pool, mig_slot, out):
        """12-23: the pool account at processed: present at a node slot BEFORE the migration slot = an older pool
        (older True). Absent, or present at >= the migration slot (created now, or unknown) = fire."""
        try:
            t = self.clock()
            r = self.rpc("getAccountInfo", [pool, {"encoding": "base64", "commitment": "processed",
                                                   "dataSlice": {"offset": 0, "length": 0}}]) or {}
            slot = (r.get("context") or {}).get("slot")
            exists = r.get("value") is not None
            out.update({"slot": slot, "exists": exists, "ms": round(1000 * (self.clock() - t), 1),
                        "older": bool(exists and slot is not None and mig_slot and slot < mig_slot)})
        except Exception as e:  # noqa: BLE001
            out["error"] = repr(e)[:120]

    def _crew_gates(self, curve, rec, t_mig=None):
        """Live gates on the bundled curve (Jerome 12-21: rts <= 0.35, top10 < 0.5; 12-26 'same settings as the ride
        trader': top10 / top1 from real balances when GRAD_HOLDERS=bal, top1 cut GRAD_CREW_MAX_TOP1). Unknown = skip
        (the curve was never watched / history not loaded): the study scored only curves with a known rts."""
        cut1 = getattr(self, "crew_max_top1", 0.0) or 0.0
        if self.rts is None:
            return "no rts tracker (GRAD_RTS off)" if (self.crew_max_rts > 0 or self.crew_max_top10 > 0 or cut1 > 0) \
                else None
        v = self.rts.value(curve)
        rec.update(v)
        # 12-26: a bundled migration usually jumps from outside the history tail window (cap + 1 SOL) to complete,
        # so its rts is 'ready' but counts trades only up to where the history load began (rts_state 'tail',
        # rts_unread_sol = SOL traded since). GRAD_CREW_RTS_FRESH=1 = skip those as unknown (never on a stale rts);
        # 0 (default, as before) = use that rts, the row says rts_fresh false.
        if rec.get("rts") is None and rec.get("rts_stale") is not None and not getattr(self, "crew_rts_fresh", False):
            rec["rts"] = rec["rts_stale"]
            rec["rts_state"] = "ready (stale)"
        rec["crew_rts_cut"], rec["crew_top10_cut"] = self.crew_max_rts or None, self.crew_max_top10 or None
        rec["crew_top1_cut"] = cut1 or None
        if getattr(self, "holders", None) is not None and getattr(self, "holders_mode", "off") == "bal":
            Arm._crew_balances(self, curve, rec, t_mig)
        gates = []
        if self.crew_max_rts > 0:
            gates.append(("rts", self.crew_max_rts, ">", "GRAD_CREW_MAX_RTS",
                          "rts unknown (history %s, chunks %s)" % (rec.get("rts_state"), rec.get("rts_chunks"))))
        src = rec.get("top_src") or "history %s" % rec.get("rts_state")
        if self.crew_max_top10 > 0:
            gates.append(("top10", self.crew_max_top10, ">=", "GRAD_CREW_MAX_TOP10", "top10 unknown (%s)" % src))
        if cut1 > 0:
            gates.append(("top1", cut1, ">", "GRAD_CREW_MAX_TOP1", "top1 unknown (%s)" % src))
        misses = []
        for name, cut, op, env, unknown in gates:
            v = rec.get(name)
            if v is None:
                return misses[0][0] if misses else unknown
            if (v > cut) if op == ">" else (v >= cut):
                lim = cut * (1 + (getattr(self, "crew_flip_pct", 0) or 0) / 100.0)
                misses.append(("%s %.3f %s %s %.3f" % (name, v, op, env, cut), name, v, cut, v <= lim + 1e-12))
        if not misses:
            return None
        if not (getattr(self, "crew_flip_pct", 0) > 0) or not all(x[4] for x in misses):
            return misses[0][0]
        # 01-02 borderline coin (Jerome: every miss within 10% of its cut, several misses allowed as long as none is
        # past its borderline range): a fresh flip on every decision, i.e. every new genuine attempt (a 3012 re-arm
        # decides again and flips again)
        band = [[x[1], round(x[2], 4), x[3]] for x in misses]
        yes = self.rng.random() < self.crew_flip_odds
        self.crew_flips[curve] = self.crew_flips.get(curve, 0) + 1
        if len(self.crew_flips) > 20000:
            self.crew_flips = {}
        rec["flip"] = {"yes": yes, "band": band, "odds": self.crew_flip_odds, "margin_pct": self.crew_flip_pct,
                       "n_on_coin": self.crew_flips[curve]}
        self.sn["crew_flip_" + ("yes" if yes else "no")] = self.sn.get("crew_flip_" + ("yes" if yes else "no"), 0) + 1
        if yes:
            return None
        return "borderline (%s, within %g%%), coin flip said no" % ("; ".join(x[0] for x in misses), self.crew_flip_pct)

    def _crew_balances(self, curve, rec, t_mig):
        """12-26 crew top10 / top1 from balances (GRAD_HOLDERS=bal): the newest balance read of this curve that
        FINISHED BEFORE the migration shred reached us (a later read can see the new pool's token vault, ~20.7% of
        supply, as a holder), at most GRAD_CREW_HOLD_AGE_S old. None -> unknown (skip), unless
        GRAD_CREW_HIST_FALLBACK=1 (history figures, top_src says so). History figures stay as top10_hist / top1_hist."""
        rec["top10_hist"], rec["top1_hist"] = rec.get("top10"), rec.get("top1")
        cur = self.holders.value(curve)
        age = cur.get("hold_age_s")
        since_mig = (self.clock() - t_mig) if t_mig is not None else 0.0
        rec["top_bal_age_s"], rec["top_bal_reads"] = age, cur.get("hold_checks")
        rec["top_bal_holders"] = cur.get("hold_holders")
        max_age = getattr(self, "crew_hold_age_s", CREW_HOLD_AGE_S)
        if cur.get("hold_top10") is not None and age is not None and since_mig <= age <= max_age + since_mig:
            rec["top10"], rec["top1"] = cur["hold_top10"], cur["hold_top1"]
            rec["top_src"] = "balances"
            rec["top_bal_before_mig_s"] = round(age - since_mig, 2)
            return
        if age is None:
            why = "no balance read (%s)" % cur.get("hold_state")
        elif age < since_mig:
            why = "balance read after the migration"
        else:
            why = "balance read %.0f s before the migration > %.0f" % (age - since_mig, max_age)
        if getattr(self, "crew_hist_fallback", False) and rec.get("top10") is not None:
            rec["top_src"] = "history (%s)" % why
            return
        rec["top10"] = rec["top1"] = None
        rec["top_src"] = "balances: %s" % why

    def _crew_pool_check(self, info, rec):
        """One pool read before the buy: SOL already bought into the pool since it opened = vault quote + boost -
        the curve's ~85 real SOL (a migration opens the pool at that, boost included). Skip at >= GRAD_CREW_BIG_SOL
        (bundled1: a >= 5 SOL buy in the migration slot n18 -6.5%, 2nd half -15%) or when the read is already more
        than GRAD_CREW_MAX_LAG_SLOTS past the migration (edge +4.9% at lag 1, +1.8% lag 2, +1.1% lag 3). Net of
        sells and everything up to the read slot, so it is a little stricter than the study's single-buy test."""
        # 12-21 Jerome ('the three empty vault reads should have been buys'): the shred migration reaches us before
        # the RPC node has processed that slot, so ONE processed read found no pool yet (vault account missing ->
        # 'empty vault' skip on bundles that passed every gate). Now: read with minContextSlot = migration slot and
        # retry every GRAD_CREW_READ_STEP_S until the vault shows SOL, up to GRAD_CREW_READ_WAIT_S; the late check
        # below still caps how far past the migration the read may be.
        wait = getattr(self, "crew_read_wait_s", 2.0)
        step = getattr(self, "crew_read_step_s", 0.05)
        t0, n, st, err = self.clock(), 0, None, None
        while True:
            n += 1
            try:
                st, err = self._ride_tp_read(info, rec.get("slot")), None
            except Exception as e:     # noqa: BLE001  (-32016 'minimum context slot not reached' while the node lags)
                st, err = None, e
            if st is not None and st.get("quote"):
                break
            if self.clock() - t0 >= wait:
                break
            self.sleep(step)
        rec["pool_reads"], rec["pool_wait_ms"] = n, round(1000 * (self.clock() - t0), 1)
        if st is None:
            return "pool not readable after %d reads / %.1f s (%s)" % (n, wait, repr(err)[:80])
        if not st.get("quote"):
            return "pool not readable (empty vault after %d reads / %.1f s, node slot %s)" % (n, wait, st.get("slot"))
        q = (int(st["quote"]) + int(st.get("vq") or 0)) / 1e9
        rec.update(pool_read_slot=st.get("slot"), pool_q_sol=round(q, 4), pool_in_sol=round(q - POOL_OPEN_SOL, 4))
        if rec.get("slot") and st.get("slot"):
            rec["pool_read_lag"] = st["slot"] - rec["slot"]
        if self.crew_big_sol > 0 and rec["pool_in_sol"] >= self.crew_big_sol:
            return "big buy: %.2f SOL into the pool by slot +%s >= GRAD_CREW_BIG_SOL %.1f" % (
                rec["pool_in_sol"], rec.get("pool_read_lag"), self.crew_big_sol)
        if self.crew_max_lag > 0 and (rec.get("pool_read_lag") or 0) > self.crew_max_lag:
            return "late: pool read %s slots after the migration > GRAD_CREW_MAX_LAG_SLOTS %d" % (
                rec["pool_read_lag"], self.crew_max_lag)
        return None

    def _trail_arm_txt(self, tr):
        a = getattr(self, "trail_arm_pct", 0.0) or 0.0
        if a <= 0:
            return "armed above cost"
        return "armed at +%g%% over cost, earliest trail exit %+.1f%%" % (a, ((1 + a / 100.0) * (1 - tr / 100.0) - 1) * 100)

    def set_crew_max_open(self, n):
        """GRAD_CREW_MAX_OPEN: how many tester bags may be open at once (default 1 = the old single bag)."""
        self.crew_max_open = max(1, int(n or 1))
        self.crew_busy = CrewSlots(self.crew_max_open)

    def _lw_push(self, wait_s):
        """01-01 (two tester bags at once): a long land wait for one thread. The old save / restore of
        self.land_wait_s could leave it at the long value when two threads overlapped; now the first push saves the
        normal value and the last pop restores it."""
        with self._lw_lock:
            if self._lw_n == 0:
                self._lw_saved = self.land_wait_s
            self._lw_n += 1
            self.land_wait_s = wait_s

    def _lw_pop(self):
        with self._lw_lock:
            self._lw_n = max(0, self._lw_n - 1)
            if self._lw_n == 0:
                self.land_wait_s = self._lw_saved

    def crew_exit(self):
        return {"tp": self.crew_tp_pct, "sl": self.crew_sl_pct, "trail": self.crew_trail_pct,
                "sl_delay": self.crew_sl_delay_s, "poll": getattr(self, "crew_poll_s", CREW_POLL_S)}

    def _crew_variant(self, info):
        """Pool buy of GRAD_CREW_SOL (min_out = seed-price tokens - GRAD_CREW_SLIP_BPS) + Sender tip, one tx."""
        lam = int(self.crew_sol * 1e9)
        st = info["st"]
        exp = cp.expected_tokens(st, lam)
        min_out = max(1, exp * (10_000 - self.crew_slip_bps) // 10_000)
        guard = None
        if getattr(self, "crew_shred_fire", False) and self.crew_big_sol > 0:
            guard = crew_big_guard(st, lam, self.crew_big_sol)
            min_out = max(min_out, guard)
        saved = self.b.nonce_pub
        self.b.nonce_pub = saved or self.b.me     # buy_ixs starts with a nonce advance: dropped below
        try:
            buy = self.b.buy_ixs(st, lam, min_out, self.micro)
        finally:
            self.b.nonce_pub = saved
        ixs = self.b.budget(self.micro, self.cu_buy) + buy[3:]
        tip_sol = 0.0
        if self.sender_swqos_url:
            ixs.append(self.b.tip_ix(cp._pick(cp.SENDER_TIPS, info["curve"] + "crew"), RIDE_SENDER_TIP))
            tip_sol = RIDE_SENDER_TIP / 1e9
        raw, sig, size = gc.compile_tx(self.b.kp, ixs, self.recent_bh or self.latest_blockhash(),
                                       [self.alt] if self.alt else [], static_tips=True)
        fee_sol = self.micro * self.cu_buy / 1e15 + tip_sol
        v = {"route": "fanout", "raw": raw, "sig": sig, "raws": [raw], "sigs": [sig], "tip_sol": tip_sol}
        return v, {"crew_sol": self.crew_sol, "exp_tokens": exp, "min_out": min_out, "slip_bps": self.crew_slip_bps,
                   "big_guard": guard, "min_out_vs_exp": round(min_out / exp, 4) if exp else None,
                   "size": size, "fee_sol": round(fee_sol, 6), "need_sol": lam / 1e9 + 0.0045}

    def _trade_crew(self, info, rec, v):
        """Armed crew buy: staked + Sender (resent 50 ms), plain hold GRAD_CREW_HOLD_S from landing (Jerome 12-21:
        300 s, no SL / trail / TP; a watch runs only if one is set), sell through the ride fan-out. Runs under its
        OWN lock (crew_busy), beside a ride trade. P&L = the crew ledger: lamport change of our wallet in each of
        the tester's landed txs (buy, sells, token account close), read from getTransaction, never a wallet
        difference (a ride trade may move the wallet at the same time)."""
        led = rec["crew_ledger"] = []
        counted = False
        try:
            self._bal_epoch += 1
            sent, ev = [], threading.Event()
            self._crew_begin()
            until = (int(rec["slot"]) + self.crew_max_lag) if (self.crew_max_lag > 0 and rec.get("slot")) else None
            rec["resend_until_slot"] = until
            try:
                self._ride_buy_send(v, sent.append, ev, until_slot=until)
                with self._crew_cnt:
                    self.crew_trades += 1
                    if self._crew_reserved > 0:
                        self._crew_reserved -= 1
                counted = True
                rec.update({"kind": "garm_trade", "crew": True, "ride": False, "bal_before": self._last_bal,
                            "variants": [{"route": v["route"], "sig": v["sig"], "tip_sol": v["tip_sol"]}]})
                rec.pop("skip", None)
                landed = self._await_land([v])
                ev.set()
                if landed is None:
                    # 12-23: a buy already sent stays valid ~150 slots (recent blockhash): keep watching its status
                    # so a late landing is never left as an unmanaged bag
                    self._lw_push(CREW_LATE_WATCH_S)
                    try:
                        landed = self._await_land([v], poll=0.5)
                    finally:
                        self._lw_pop()
                    rec["late_watch"] = True
                rec["send_results"] = list(sent)
                # 01-01: re-arm at once on 3012 (before the ledger read), so the real migration's shred is not dropped
                self._crew_rearm(rec, landed)
                buy_d = self._crew_tx_delta(landed["sig"]) if landed is not None else 0
                led.append({"what": "buy", "sig": landed and landed["sig"], "lam": buy_d})
            finally:
                self._crew_end(led[-1]["lam"] if led else 0)
                with self._crew_cnt:      # the buy is in _last_bal now: the wallet check stops counting it apart
                    if rec.get("crew_pend_lam") and not rec.get("_pend_done"):
                        self._crew_pend_lam = max(0, self._crew_pend_lam - int(rec["crew_pend_lam"]))
                        rec["_pend_done"] = True
            prog = info["prog"]
            tok_acct = cp.ata(self.b.me, prog, info["mint"])
            if landed is not None:
                rec.update({"landed_route": landed["route"], "landed_sig": landed["sig"],
                            "landed_slot": landed["slot"], "landed_err": landed["err"]})
                if rec.get("slot") and landed.get("slot"):
                    rec["land_slots_after_mig"] = landed["slot"] - rec["slot"]
            else:
                rec["landed"] = None
            tokens = self._ride_bag_landed(tok_acct, landed, rec)
            rec["tokens"] = tokens
            if not tokens:
                with self._crew_cnt:
                    self.crew_trades -= 1
                rec["trade_counted"] = False
            else:
                if buy_d is not None:
                    rec["cost_lam"] = -int(buy_d) - self._rent_of(tok_acct)
                m8 = (info.get("mint") or "")[:8]
                ex = self.crew_exit()
                watch = ex["tp"] > 0 or ex["sl"] > 0 or ex["trail"] > 0
                rec["crew_exit"] = dict(ex, hold_s=self.crew_hold_s)
                self._crew_fill_view(info, rec, landed, tokens)
                late = bool(until and landed and landed.get("slot") and landed["slot"] > until)
                if late:
                    # 12-23: paper refuses entries > GRAD_CREW_MAX_LAG_SLOTS after the migration; a live buy that
                    # still landed late (sent before the stop) is sold at once, never held
                    rec["late_fill"] = True
                    rec["exit"] = "late_fill"
                    self.log("[garm] CREW LATE FILL %s landed slot %s > migration %s + %d: selling at once" % (
                        m8, landed["slot"], rec.get("slot"), self.crew_max_lag))
                elif self.crew_hold_s > 0 and watch and rec.get("cost_lam"):
                    t_hold = time.time()
                    tpr = self._ride_tp_watch(info, rec, tokens, rec["cost_lam"], self.crew_hold_s, ex=ex,
                                              tok_acct=tok_acct)
                    rec["tp"] = tpr
                    rec["exit"] = tpr["which"] if tpr["hit"] else "hold_backstop"
                    if tpr.get("which") == "closed_outside":
                        # 12-26: dashboard Close / sellbag sold the bag: end the hold, book that sale in the ledger
                        rec["sell"] = self._outside_sale(info, tok_acct, t_hold - 5)
                        self.log("[garm] CREW %s bag sold OUTSIDE grad_arm (dashboard Close?) at +%.1f s: ending the "
                                 "hold (%s)" % (m8, tpr["s_to_hit"], rec["sell"].get("found_by") or "sale tx not found"))
                else:
                    if watch and not rec.get("cost_lam"):
                        rec["tp"] = {"skipped": "buy cost unreadable"}
                    self.sleep(self.crew_hold_s)
                    rec["exit"] = "hold_end"
                self._crew_begin()
                d = 0
                try:
                    if rec["exit"] == "closed_outside":
                        sig = (rec.get("sell") or {}).get("sell_sig")
                        if sig:
                            dd = self._crew_tx_delta(sig)
                            led.append({"what": "sell (outside)", "sig": sig, "lam": dd})
                            d += dd or 0
                    else:
                        self.log("[garm] CREW %s exit %s: selling" % (m8, rec["exit"]))
                        rec["sell"] = self._ride_sell(info, tok_acct, self_crank=False)
                        for t in self._crew_landed_tries(rec["sell"].get("tries") or []):
                            dd = self._crew_tx_delta(t)
                            led.append({"what": "sell", "sig": t, "lam": dd})
                            d += dd or 0
                finally:
                    self._crew_end(d)
                if self._token_balance(tok_acct):
                    self._crew_begin()
                    d = 0
                    try:
                        self._bag_left_check(info, rec, tok_acct, "CREW")
                        sigs = [x["sell_sig"] for x in (rec.get("late_sell"), rec.get("sell_retry")) if x and
                                x.get("sell_sig")]
                        for t in sigs:
                            dd = self._crew_tx_delta(t)
                            led.append({"what": "sell (late)", "sig": t, "lam": dd})
                            d += dd or 0
                    finally:
                        self._crew_end(d)
            self._crew_begin()
            d = 0
            try:
                rec["close"] = self._close_token(tok_acct, prog)
                if (rec["close"] or {}).get("sig"):
                    d = self._crew_tx_delta(rec["close"]["sig"])
                    led.append({"what": "close", "sig": rec["close"]["sig"], "lam": d})
            finally:
                self._crew_end(d or 0)
            rec["crew_ledger_unread"] = [x["what"] for x in led if x["lam"] is None and x["sig"]]
            rec["true_net_sol"] = sum(x["lam"] or 0 for x in led) / 1e9
            rec["pnl_basis"] = "crew ledger (own txs)"
            rec["bal_after"] = self._last_bal
            with self._crew_cnt:
                self.crew_net_sol += rec["true_net_sol"]
                rec["crew_net_sol"] = round(self.crew_net_sol, 6)
            self.write(rec)
            self.log("[garm] TRADE crew %s landed %s exit %s net %+.4f SOL (crew run %+.4f, %d trades)%s" % (
                (info.get("mint") or "")[:8], rec.get("landed_slot"), rec.get("exit"), rec["true_net_sol"],
                self.crew_net_sol, self.crew_trades,
                (" | ledger unread: %s" % ",".join(rec["crew_ledger_unread"])) if rec["crew_ledger_unread"] else ""))
        except Exception as e:      # noqa: BLE001
            rec["error"] = repr(e)[:300]
            self.log("[garm] CREW TRADE ERROR %s: %s" % ((info.get("mint") or "")[:8], rec["error"][:160]))
            if self.fire:
                # 12-26: never leave the tester's bag unsold after an error (e.g. a 429 left after retries)
                try:
                    self._crew_begin()
                    d = 0
                    try:
                        tok_acct = cp.ata(self.b.me, info["prog"], info["mint"])
                        Arm._rescue_bag(self, info, rec, tok_acct)
                        for sl_ in rec.get("rescue_sells") or []:
                            for t in self._crew_landed_tries((sl_ or {}).get("tries") or []):
                                dd = self._crew_tx_delta(t)
                                led.append({"what": "sell (rescue)", "sig": t, "lam": dd})
                                d += dd or 0
                    finally:
                        self._crew_end(d)
                    if led:
                        rec["true_net_sol"] = sum(x["lam"] or 0 for x in led) / 1e9
                        rec["pnl_basis"] = "crew ledger (own txs, after an error)"
                        rec["crew_ledger_unread"] = [x["what"] for x in led if x["lam"] is None and x["sig"]]
                        with self._crew_cnt:
                            self.crew_net_sol += rec["true_net_sol"]
                            rec["crew_net_sol"] = round(self.crew_net_sol, 6)
                except Exception as e2:  # noqa: BLE001
                    rec["rescue_error"] = repr(e2)[:200]
            self.write(rec)
        finally:
            self._bal_epoch += 1
            self._crew_release(rec, counted)

    # -- crew ledger (12-21: tester beside the ride) -----------------------------------------------------------
    def _crew_open(self):
        return self.crew_busy.locked() or self._crew_inflight > 0

    def _crew_begin(self):
        """A crew tx is about to go out: ride P&L reads wait until it is booked."""
        with self._ledger:
            self._crew_inflight += 1
            self._crew_seq += 1

    def _crew_end(self, lam):
        """Book a crew tx's lamport change into the ledger and _last_bal (None = unreadable, booked as 0)."""
        with self._ledger:
            d = int(lam or 0)
            self._crew_flow += d
            if self._last_bal is not None:
                self._last_bal = int(self._last_bal) + d
            self._crew_inflight = max(0, self._crew_inflight - 1)
            self._crew_seq += 1

    def _crew_tx_delta(self, sig, wait_s=None):
        """Lamport change of our wallet in one landed tx (post - pre, fee included); None if not readable in time."""
        wait_s = CREW_TX_WAIT_S if wait_s is None else wait_s
        t0 = self.clock()
        while True:
            try:
                tx = self.rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                                       "commitment": "confirmed"}])
            except Exception:   # noqa: BLE001
                tx = None
            if tx and tx.get("meta"):
                keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
                keys = [k.get("pubkey") if isinstance(k, dict) else k for k in keys]
                if self.b.me in keys:
                    i = keys.index(self.b.me)
                    m = tx["meta"]
                    return int((m.get("postBalances") or [])[i]) - int((m.get("preBalances") or [])[i])
                return None
            if self.clock() - t0 >= wait_s:
                return None
            self.sleep(0.5)

    def _crew_landed_tries(self, tries):
        """Every sell try that landed (an extra one that landed with an error still paid its fee)."""
        if not tries:
            return []
        self.sleep(1.0)
        try:
            ss = self._statuses([t["sig"] for t in tries])
        except Exception:   # noqa: BLE001
            return []
        return [t["sig"] for t, st in zip(tries, ss) if st]

    def _rent_of(self, acct):
        try:
            v = (self.rpc("getAccountInfo", [acct, {"encoding": "base64", "commitment": "processed"}]) or {}).get("value")
            return int((v or {}).get("lamports") or 0)
        except Exception:   # noqa: BLE001
            return 0

    def _settle_bal(self, wait_s=None):
        """Wallet balance read while no crew tx is in flight (so a crew tx is either in both the wallet and the
        ledger, or in neither): returns (balance, crew_flow at that read, settled?)."""
        wait_s = CREW_SETTLE_WAIT_S if wait_s is None else wait_s
        t0 = self.clock()
        while True:
            while self._crew_inflight and self.clock() - t0 < wait_s:
                self.sleep(0.2)
            seq, flow = self._crew_seq, self._crew_flow
            bal = self.balance()
            ok = not self._crew_inflight and seq == self._crew_seq
            if ok or self.clock() - t0 >= wait_s:
                return bal, (flow if ok else self._crew_flow), ok

    def _settle_trade(self, rec, bal0, flow0):
        """Ride / complete trade P&L = wallet difference minus the crew tester's booked txs in between."""
        bal, flow, ok = self._settle_bal()
        rec["bal_after"] = bal
        cd = int(flow) - int(flow0 or 0)
        if cd:
            rec["crew_flow_lam"] = cd
        if not ok:
            rec["crew_unsettled"] = True
        with self._ledger:
            self._last_bal = bal
        rec["true_net_sol"] = (bal - bal0 - cd) / 1e9

    def _ride_full_need(self):
        """SOL a full-cap ride fire needs (curve ask with headroom, curve fee, slip, priority + tip, reserve)."""
        cap = self.complete_max_sol * (1 + self.ride_headroom_pct / 100.0)
        return cap * (1 + CURVE_FEE_BPS / 1e4) * (1 + self.complete_slip_bps / 1e4) + 0.005 + self.reserve_sol

    def _crew_block(self, rec, need_sol):
        """Tester's own armed checks (never the ride's lock): halt, blockhash, global loss cap, wallet keeps the
        ride's full-cap need after the tester's buy (GRAD_CREW_RIDE_RESERVE), one tester bag at a time."""
        if os.path.exists(self.halt_path):
            return "halt file"
        if not (self.recent_bh or self.nonce_bh):
            return "no recent blockhash"
        if self.start_bal - (self._last_bal or 0) >= self.max_loss_sol * 1e9:
            return "max loss reached"
        ride_on = "ride" in self.modes and self.ride_fire
        if self.busy.locked():
            # a ride bag is open: its buy is out of the wallet and not booked yet; read the wallet itself
            bal = self.balance() or 0
            rec["wallet_sol"] = round(bal / 1e9, 4)
            if bal < need_sol * 1e9:
                return "wallet %.4f SOL < tester needs %.4f (ride bag open)" % (bal / 1e9, need_sol)
        else:
            bal = int(self._last_bal or 0)
            rec["wallet_sol"] = round(bal / 1e9, 4)
            res = self._ride_full_need() if (ride_on and self.crew_ride_reserve) else 0.0
            rec["ride_reserve_sol"] = round(res, 4)
            if bal < (need_sol + res) * 1e9:
                return "wallet %.4f SOL < tester %.4f + ride reserve %.4f" % (bal / 1e9, need_sol, res)
        mint = rec.get("mint")
        with self._crew_cnt:
            slots = self.crew_busy
            if mint and mint in self.crew_bags:
                return "tester already holds a bag on this coin"
            if self.crew_trades + self._crew_reserved >= self.crew_max_trades:
                return "crew max trades %d reached (incl. %d being opened)" % (self.crew_max_trades, self._crew_reserved)
            if slots.open >= slots.n:
                return "tester busy (%d of %d tester bags open)" % (slots.open, slots.n)
            if slots.open and self.crew_net_sol - slots.open * self.crew_sol <= -self.crew_max_loss_sol:
                # 01-01: the loss stop counts the open bags at their full cost (worst case) before a second one
                return "crew max loss %.3f SOL with %d bag(s) open (realised %.4f - open %.3f)" % (
                    self.crew_max_loss_sol, slots.open, self.crew_net_sol, slots.open * self.crew_sol)
            res_ = rec.get("ride_reserve_sol") or 0.0
            if self._crew_pend_lam and int(rec.get("wallet_sol", 0) * 1e9) - self._crew_pend_lam < (need_sol + res_) * 1e9:
                # 01-01: another tester bag's buy is out and not booked in _last_bal yet: count it
                return "wallet %.4f SOL - %.4f in a tester buy not booked yet < tester needs %.4f%s" % (
                    rec.get("wallet_sol", 0), self._crew_pend_lam / 1e9, need_sol,
                    (" + ride reserve %.4f" % res_) if res_ else "")
            if not slots.acquire(blocking=False):
                return "tester busy (%d of %d tester bags open)" % (slots.open, slots.n)
            self._crew_reserved += 1
            self._crew_pend_lam += int(need_sol * 1e9)
            if mint:
                self.crew_bags[mint] = time.time()
            rec["crew_open_at_buy"] = slots.open
            rec["crew_pend_lam"] = int(need_sol * 1e9)
        return None

    def _crew_release(self, rec, counted):
        """Free the tester slot taken in _crew_block (end of _trade_crew, whatever happened)."""
        with self._crew_cnt:
            if not counted and self._crew_reserved > 0:
                self._crew_reserved -= 1
            if rec.get("crew_pend_lam") and not rec.get("_pend_done"):
                self._crew_pend_lam = max(0, self._crew_pend_lam - int(rec["crew_pend_lam"]))
                rec["_pend_done"] = True
            m = rec.get("mint")
            if m and self.crew_bags.get(m) is not None and not rec.get("_bag_freed"):
                self.crew_bags.pop(m, None)
                rec["_bag_freed"] = True
        self.crew_busy.release()

    @rpc_lo
    def _crew_paper(self, info, rec):
        """Paper version for every crew match we did not trade: entry = GRAD_CREW_SOL at the first readable pool
        state at or after the migration slot (vaults + boost, pool fee), then the same exit watch on that bag.
        12-22 Jerome ('go the paper fix'): paper counts a trade only when the real order would have filled, so it
        refuses (row paper_refused, no paper_pct / paper_net_sol; would_pct kept) when (1) the order's min_out
        (incl. crew_big_guard on shred fires) exceeds the tokens the entry state gives = >= GRAD_CREW_BIG_SOL got in
        ahead of us, (2) the entry read is more than GRAD_CREW_MAX_LAG_SLOTS after the migration, (3) the pool's
        first successful tx is not in the migration slot (a failed migrate attempt, or an older pool). Every row
        logs pool_in_sol (SOL already in the pool at entry) and the lag; paper_v 2 marks the new rows."""
        out = {"kind": "garm_crew_paper", "mode": "crew", "curve": info["curve"], "mint": info.get("mint"),
               "slot": rec.get("slot"), "skip": rec.get("skip"), "paper_v": 2,
               "shred_fire": rec.get("shred_fire"), "min_out": rec.get("min_out"), "big_guard": rec.get("big_guard")}
        for k in ("ws_complete_before_mig", "ws_slot", "ws_rem_sol"):
            out[k] = rec.get(k)
        try:
            lam, t0, st = int(self.crew_sol * 1e9), self.clock(), None
            mig_slot = rec.get("slot")
            while self.clock() - t0 < 10.0:
                try:
                    st = self._ride_tp_read(info, mig_slot)
                except Exception:   # noqa: BLE001  (-32016 while the node has not reached the migration slot)
                    st = None
                if st and st.get("base") and st.get("quote"):
                    break
                st = None
                self.sleep(0.15)
            if st is None:
                out["error"] = "pool not readable within 10 s"
                out["paper_refused"] = "pool not readable within 10 s (no pool = a real buy fails)"
                return self.write(out)
            fee = info["st"]["fee_bps"]
            q_all = int(st["quote"]) + int(st["vq"] or 0)
            tokens = cp.amount_out(lam, q_all, int(st["base"]), fee)
            out.update({"entry_slot": st.get("slot"), "entry_s": round(self.clock() - t0, 3), "tokens": tokens,
                        "entry_quote_sol": round(st["quote"] / 1e9, 4), "entry_boost_sol": round(st["vq"] / 1e9, 4),
                        "pool_in_sol": round(q_all / 1e9 - POOL_OPEN_SOL, 4)})
            if mig_slot and st.get("slot"):
                out["entry_slots_after_mig"] = st["slot"] - mig_slot
            refused = None
            mo = rec.get("min_out")
            if mo and tokens < mo:
                refused = "min_out: entry gives %d tokens < order min_out %d (%.2f SOL in the pool ahead of us)" % (
                    tokens, mo, out["pool_in_sol"])
            elif self.crew_max_lag > 0 and (out.get("entry_slots_after_mig") or 0) > self.crew_max_lag:
                refused = "late: entry read %s slots after the migration > GRAD_CREW_MAX_LAG_SLOTS %d" % (
                    out["entry_slots_after_mig"], self.crew_max_lag)
            if refused:
                out["paper_refused"] = refused
                out["skip"] = "%s; paper refused (%s)" % (rec.get("skip"), refused.split(":")[0])
                self.log("[garm] CREW PAPER %s REFUSED %s" % ((info.get("mint") or "")[:8], refused))
                return self.write(out)
            ex = self.crew_exit()
            t0_hold = self.clock()
            if ex["tp"] > 0 or ex["sl"] > 0 or ex["trail"] > 0:
                tpr = self._ride_tp_watch(info, out, tokens, lam, self.crew_hold_s, ex=ex)
            else:     # plain hold (Jerome 12-21): one read at the end, no 0.15 s polling
                self.sleep(self.crew_hold_s)
                tpr = self._ride_tp_watch(info, out, tokens, lam, 0.0, ex=ex)
            tpr.pop("path", None)
            out["tp"] = tpr
            out["exit"] = tpr["which"] if tpr.get("hit") else "hold_end"
            pct = tpr.get("hit_pct") if tpr.get("hit") else tpr.get("last_pct")
            if tpr.get("hit"):
                # 12-23 coordinator: book the stop at the NEXT pool state after the tripping read (as the crewexit
                # replay does; a real sell lands after the read), and keep the plain-hold result of the same bag
                pct = self._crew_paper_after_hit(info, out, tpr, tokens, lam, t0_hold)
            out["would_pct"] = pct
            mv = self._crew_mig_verify(info, mig_slot)
            out.update(mv)
            if mv.get("mig_ok") is False:
                out["paper_refused"] = mv["mig_why"]
                out["skip"] = "%s; paper refused (migration)" % rec.get("skip")
                self.log("[garm] CREW PAPER %s REFUSED %s (would %s%%)" % (
                    (info.get("mint") or "")[:8], mv["mig_why"], pct))
                return self.write(out)
            out["paper_pct"] = pct
            out["paper_net_sol"] = round(lam / 1e9 * (pct or 0) / 100.0, 6) if pct is not None else None
            self.log("[garm] CREW PAPER %s exit %s %s%%%s (pool in %+.2f SOL, +%s slots)" % (
                (info.get("mint") or "")[:8], out["exit"], pct,
                (" (trip %s%%, plain hold %s%%)" % (tpr.get("hit_pct"), out.get("plain_pct"))) if tpr.get("hit") else "",
                out["pool_in_sol"], out.get("entry_slots_after_mig")))
        except Exception as e:   # noqa: BLE001
            out["error"] = repr(e)[:300]
        self.write(out)

    def _crew_paper_after_hit(self, info, out, tpr, tokens, lam, t0_hold):
        """Paper exit hit (SL / TP / trail): (1) fill = first pool read whose slot is past the tripping read's slot
        (up to CREW_FILL_WAIT_S; else the newest read), booked as the paper result; hit_pct stays as the trip;
        (2) sleep to the end of GRAD_CREW_HOLD_S and read once more = plain_pct (what the plain hold would have
        booked), so stopped and plain results compare on the same trades. Returns the booked %."""
        fee = info["st"]["fee_bps"]
        fill, t1 = None, self.clock()
        while self.clock() - t1 < CREW_FILL_WAIT_S:
            try:
                st = self._ride_tp_read(info)
                _v, pc = tp_value(tokens, st["base"], st["quote"], st["vq"], fee, lam)
                if pc is not None:
                    fill = (st.get("slot"), round(pc, 2))
                    if not tpr.get("hit_slot") or (st.get("slot") or 0) > tpr["hit_slot"]:
                        break
            except Exception:   # noqa: BLE001
                pass
            self.sleep(self.ride_tp_poll_s)
        if fill:
            out["fill_slot"], out["fill_pct"] = fill
            out["fill_s_after_hit"] = round(self.clock() - t1, 3)
        pct = fill[1] if fill else tpr.get("hit_pct")
        out["fill_rule"] = "next_state" if fill else "trip_state (no later read)"
        try:
            rest = self.crew_hold_s - (self.clock() - t0_hold)
            if rest > 0:
                self.sleep(rest)
            st = self._ride_tp_read(info)
            _v, pc = tp_value(tokens, st["base"], st["quote"], st["vq"], fee, lam)
            out["plain_pct"] = round(pc, 2) if pc is not None else None
            out["plain_slot"] = st.get("slot")
        except Exception as e:   # noqa: BLE001
            out["plain_error"] = repr(e)[:120]
        return pct

    def _crew_mig_verify(self, info, mig_slot):
        """Did THIS migration create the pool? The pool's oldest successful tx must sit in the migration slot:
        earlier = an older pool (failed attempt on a migrated curve), later = a failed attempt (real one later).
        Unreadable -> mig_ok None (kept)."""
        pool = info["acc"]["pool"]
        try:
            sigs, _n, full = gc.oldest_sigs(self.rpc, pool)
        except Exception as e:   # noqa: BLE001
            return {"mig_ok": None, "mig_why": "pool sigs unreadable (%s)" % repr(e)[:80]}
        ok = [x for x in sigs if not x.get("err")]
        if not ok or not full:
            return {"mig_ok": None, "mig_why": "pool start not reached (%d sigs)" % len(sigs)}
        first = ok[0].get("slot")
        out = {"pool_first_slot": first}
        if not mig_slot or first is None:
            return dict(out, mig_ok=None, mig_why="no slot")
        if first == mig_slot:
            return dict(out, mig_ok=True, mig_why=None)
        if first < mig_slot:
            return dict(out, mig_ok=False, mig_why="pool older: first pool tx slot %s < migration slot %s" % (
                first, mig_slot))
        return dict(out, mig_ok=False, mig_why="failed migrate attempt: pool created at slot %s > shred slot %s" % (
            first, mig_slot))

    def _ride_fast_read(self, info, tok_acct, landed_slot):
        """12-23 Jerome ('sell back onto the curve immediately if we miss'): the curve and our token account in ONE
        getMultipleAccounts at processed with minContextSlot = our landing slot, so the answer always includes our
        buy (never a stale read). A node that has not processed that slot yet answers with an error: retried every
        GRAD_RIDE_FAST_READ_STEP_S up to GRAD_RIDE_FAST_READ_S, then None (the old reads take over)."""
        t0, n, err = self.clock(), 0, None
        while True:
            n += 1
            try:
                r = self.rpc("getMultipleAccounts", [[info["curve"], tok_acct], {
                    "encoding": "base64", "commitment": "processed", "minContextSlot": int(landed_slot)}]) or {}
                v = r.get("value") or [None, None]
                slot = (r.get("context") or {}).get("slot")
                c = gc.parse_curve(base64.b64decode(v[0]["data"][0])) if v[0] else None
                if c is not None and slot is not None and slot >= landed_slot:
                    raw = base64.b64decode(v[1]["data"][0]) if v[1] else None
                    return {"slot": slot, "complete": c["complete"], "rq": c["real_quote"], "rt": c["real_token"],
                            "tokens": token_amount(raw) or 0, "rent": int((v[1] or {}).get("lamports") or 0),
                            "reads": n, "ms": round((self.clock() - t0) * 1000, 1), "fast": True}
            except Exception as e:  # noqa: BLE001
                err = repr(e)[:120]
            if self.clock() - t0 >= self.ride_fast_read_s:
                return {"reads": n, "ms": round((self.clock() - t0) * 1000, 1), "error": err, "fast": True,
                        "timeout": True}
            self.sleep(RIDE_FAST_READ_STEP_S)

    def _ride_curve_after(self, info, landed_slot):
        """The curve right after our buy landed, read from a node at or past our landing slot (re-read up to ~2 s:
        a lagging node would show it not complete although our buy completed it)."""
        out = {}
        for _ in range(10):
            try:
                out = self.curve_seen(info["curve"])
            except Exception as e:  # noqa: BLE001
                out = {"error": repr(e)[:160]}
            if out.get("complete") is not None and (not landed_slot or (out.get("slot") or 0) >= landed_slot):
                return out
            self.sleep(0.2)
        out["stale"] = True
        if out.get("complete") is False and landed_slot and (out.get("slot") or 0) < landed_slot:
            out["complete"] = None          # unknown: don't bail on a lagging read, ride on
        return out

    def _ride_cost(self, bal0, tok_acct, flow0=None):
        """12-18 TP basis: SOL that left the wallet for our buy (incl. tips / fees), minus our token account's rent
        (refunded when it is closed). None if unreadable. flow0 (12-21): crew tester txs booked since bal0 are
        taken out (read waits up to 3 s for an in-flight tester tx)."""
        try:
            if flow0 is None:
                bal, cd = self.balance(), 0
            else:
                bal, flow, _ = self._settle_bal(3.0)
                cd = int(flow) - int(flow0)
            rent = 0
            try:
                v = (self.rpc("getAccountInfo", [tok_acct, {"encoding": "base64", "commitment": "processed"}])
                     or {}).get("value")
                rent = int((v or {}).get("lamports") or 0)
            except Exception:  # noqa: BLE001
                pass
            cost = (bal0 or 0) - bal - rent + cd
            return cost if cost > 0 else None
        except Exception:  # noqa: BLE001
            return None

    def _ride_tp_read(self, info, min_slot=None):
        """Pool base / quote vault amounts + boost (virtual quote) in one getMultipleAccounts at processed
        (min_slot = minContextSlot: the node answers only once it has processed that slot)."""
        a = info["acc"]
        cfg = {"encoding": "base64", "commitment": "processed"}
        if min_slot:
            cfg["minContextSlot"] = int(min_slot)
        r = self.rpc("getMultipleAccounts", [[a["pool_base_token_account"], a["pool_quote_token_account"], a["pool"]],
                                             cfg]) or {}
        v = r.get("value") or [None, None, None]
        raw = [base64.b64decode(x["data"][0]) if x else None for x in v]
        return {"slot": (r.get("context") or {}).get("slot"), "base": token_amount(raw[0]),
                "quote": token_amount(raw[1]), "vq": gc_pool_virtual_quote(raw[2]) or 0}

    def _ride_tp_watch(self, info, rec, tokens, cost_lam, limit_s, ex=None, tok_acct=None):
        """12-18 Jerome TP / SL (12-19 trail): poll the pool every GRAD_RIDE_TP_POLL_S until the bag is worth >= cost x
        (1 + TP) (TP > 0), <= cost x (1 - SL) (SL > 0), TRAIL % under the peak of earlier reads (armed above cost), or
        limit_s passes. Returns the row (hit, which, best / worst / last %, reads, s_to_hit) + 12-19 poll check
        (Jerome: 'as long as it polls every 0.15 seconds'): path (t, slot, %) of every read, gap_s between read
        starts, rpc_ms per read, lag_slots = newest forwarded shred slot - read slot (stats p50 / p95 / max)."""
        t0, tp, sl, tr = self.clock(), self.ride_tp_pct, self.ride_sl_pct, getattr(self, "ride_trail_pct", 0.0)
        fee = info["st"]["fee_bps"]
        peak = None      # highest % of EARLIER reads (trail checks against it, then it updates: gradfilter.exit_rule)
        sl_delay = getattr(self, "ride_sl_delay_s", 0.0)
        if ex:           # 12-21 crew tester: its own exit (Jerome: 120 s, SL 15, trail 15)
            tp, sl, tr, sl_delay = ex["tp"], ex["sl"], ex["trail"], ex["sl_delay"]
        poll = (ex or {}).get("poll") or self.ride_tp_poll_s
        out = {"tp_pct": tp, "sl_pct": sl, "trail_pct": tr, "sl_delay_s": sl_delay,
               "trail_arm_pct": getattr(self, "trail_arm_pct", 0.0), "cost_sol": round(cost_lam / 1e9, 6), "hit": False, "reads": 0,
               "errors": 0, "best_pct": None, "worst_pct": None, "last_pct": None, "poll_s": poll,
               "path": [], "gap_s": [], "rpc_ms": [], "lag_slots": []}
        prev = None
        stride, nread = 1, 0          # 12-26 path thinning: keep every read until RIDE_PATH_MAX rows, then every 2nd...
        bag_s = getattr(self, "ride_bag_check_s", 0.0) if tok_acct else 0.0
        bag = {"next": t0 + bag_s, "zeros": 0, "reads": 0, "fails": 0}
        blind_s = getattr(self, "ride_blind_s", 0.0) if tok_acct else 0.0
        t_good = t0                   # last successful pool read (blind rule)
        while True:
            el = self.clock() - t0
            if bag_s > 0 and self.clock() >= bag["next"]:
                bag["next"] = self.clock() + bag_s
                q = self._bag_read(tok_acct)
                if q is None:
                    bag["fails"] += 1
                else:
                    bag["reads"] += 1
                    bag["zeros"] = bag["zeros"] + 1 if q == 0 else 0
                    if bag["zeros"] >= 2:
                        out.update(hit=True, which="closed_outside", s_to_hit=round(el, 3), bag_reads=bag["reads"],
                                   bag_read_fails=bag["fails"], path_stride=stride)
                        return self._tp_close(out)
            r0 = self.clock()
            r0 = self.clock()
            if prev is not None:
                out["gap_s"].append(round(r0 - prev, 4))
            prev = r0
            try:
                st = self._ride_tp_read(info)
                out["rpc_ms"].append(round(1000 * (self.clock() - r0), 1))
                hi = getattr(self, "shred_slot_hi", 0)
                if hi and st.get("slot"):
                    out["lag_slots"].append(hi - st["slot"])
                val, pct = tp_value(tokens, st["base"], st["quote"], st["vq"], fee, cost_lam)
                out["reads"] += 1
                t_good = self.clock()
                if pct is not None:
                    out["last_pct"] = round(pct, 2)
                    if nread % stride == 0:
                        out["path"].append([round(el, 3), st.get("slot"), round(pct, 2)])
                        if len(out["path"]) >= RIDE_PATH_MAX:
                            out["path"] = out["path"][::2]
                            stride *= 2
                    nread += 1
                    armed = peak is not None and trail_armed(peak, getattr(self, "trail_arm_pct", 0.0))
                    if tr > 0 and armed and out.get("trail_armed_s") is None:
                        out.update(trail_armed_s=round(el, 3), trail_armed_peak=round(peak, 2))
                    trail_hit = bool(tr > 0 and armed
                                     and (1 + pct / 100.0) <= (1 + peak / 100.0) * (1 - tr / 100.0))
                    peak = pct if peak is None else max(peak, pct)
                    if out["best_pct"] is None or pct > out["best_pct"]:
                        out.update(best_pct=round(pct, 2), best_s=round(el, 2))
                    if out["worst_pct"] is None or pct < out["worst_pct"]:
                        out.update(worst_pct=round(pct, 2), worst_s=round(el, 2))
                    which = ("sl" if sl > 0 and el >= sl_delay and pct <= -sl else "tp" if tp > 0 and pct >= tp
                             else "trail" if trail_hit else None)
                    if which:
                        if out["path"] and out["path"][-1][0] != round(el, 3):
                            out["path"].append([round(el, 3), st.get("slot"), round(pct, 2)])
                        out.update(hit=True, which=which, s_to_hit=round(el, 3), hit_slot=st["slot"], hit_val_sol=round(val / 1e9, 6),
                                   hit_pct=round(pct, 2), hit_quote_sol=round(st["quote"] / 1e9, 4),
                                   hit_boost_sol=round(st["vq"] / 1e9, 4))
                        return self._tp_close(out)
            except Exception as e:  # noqa: BLE001
                out["errors"] += 1
                out["last_error"] = repr(e)[:120]
                if blind_s > 0 and self.clock() - t_good >= blind_s:
                    out.update(hit=True, which="blind", s_to_hit=round(el, 3), blind_s=round(self.clock() - t_good, 2),
                               path_stride=stride, bag_reads=bag["reads"], bag_read_fails=bag["fails"])
                    return self._tp_close(out)
            if el >= limit_s:
                out.update(path_stride=stride, bag_reads=bag["reads"], bag_read_fails=bag["fails"])
                return self._tp_close(out)
            self.sleep(poll)

    def _bag_read(self, acct):
        """12-26 strict bag read for the hold: token amount (int), 0 only when the node answers with a zero balance
        or says the account no longer exists; None on any other failure (never counted as zero)."""
        try:
            v = (self.rpc("getTokenAccountBalance", [acct, {"commitment": "confirmed"}]) or {}).get("value")
        except Exception as e:      # noqa: BLE001
            return 0 if "could not find account" in str(e).lower() else None
        if not isinstance(v, dict) or v.get("amount") is None:
            return None
        try:
            return int(v["amount"])
        except (TypeError, ValueError):
            return None

    def _outside_sale(self, info, tok_acct, t_from):
        """12-26: the sale that emptied our bag outside grad_arm. First the dashboard's sellbag row
        (grad-sellbag.jsonl, same mint, written after t_from), else the newest successful tx on our token account."""
        out = {"sold_by": "outside (dashboard close / sellbag)", "outside": True, "tries": []}
        try:
            path = os.path.join(HERE, "grad-sellbag.jsonl")
            best = None
            if os.path.exists(path):
                with open(path) as fh:
                    for line in fh.readlines()[-200:]:
                        try:
                            r = json.loads(line)
                        except ValueError:
                            continue
                        if (r.get("kind") == "garm_sellbag" and r.get("mint") == info.get("mint")
                                and (r.get("t") or 0) >= t_from and (r.get("sell") or {}).get("sell_sig")):
                            best = r
            if best:
                out.update(sell_sig=best["sell"]["sell_sig"], sell_slot=best["sell"].get("sell_slot"),
                           sellbag_sol_out=best.get("sol_out"), found_by="sellbag row")
                return out
        except Exception as e:      # noqa: BLE001
            out["sellbag_error"] = repr(e)[:120]
        try:
            sigs = self.rpc("getSignaturesForAddress", [tok_acct, {"limit": 10, "commitment": "confirmed"}]) or []
            ok = [x for x in sigs if not x.get("err")]
            if ok:
                out.update(sell_sig=ok[0]["signature"], sell_slot=ok[0].get("slot"), found_by="token account history")
        except Exception as e:      # noqa: BLE001
            out["sig_error"] = repr(e)[:120]
        return out

    @staticmethod
    def _tp_close(out):
        """Lists -> stats {n, p50, p95, max} (the path stays for the poll check)."""
        for k in ("gap_s", "rpc_ms", "lag_slots"):
            xs = sorted(out.pop(k, None) or [])
            if xs:
                out[k] = {"n": len(xs), "p50": xs[len(xs) // 2], "p95": xs[int(0.95 * (len(xs) - 1))], "max": xs[-1]}
        return out

    def _ride_hold_and_sell(self, info, rec, tok_acct, t_land):
        """Curve complete (holders frozen): wait for a bot's migration and sell at once, else crank + sell ourselves."""
        self.log("[garm] RIDE ARMED %s bag %s tokens landed slot %s, waiting up to %.0f s for a bot migration" % (
            (info.get("mint") or "")[:8], rec.get("tokens"), rec.get("landed_slot"), self.ride_wait_s))
        seen = self._ride_wait(info, t_land, self.ride_wait_s, after_slot=rec.get("landed_slot"),
                               after_t=rec.get("t"))
        if seen:
            rec["mig_seen"] = {k: seen.get(k) for k in ("by", "slot", "pos", "ms", "payer")}
            rec["mig_seen"]["s_after_land"] = round(seen["t"] - t_land, 3)
            rec["exit"] = "bot_migrated"
            if self.ride_hold_s > 0:     # 12-17 Jerome option, default 0 (sell at once): hold after the migration
                rec["hold_s"] = self.ride_hold_s
                m8 = (info.get("mint") or "")[:8]
                watch = self.ride_tp_pct > 0 or self.ride_sl_pct > 0 or getattr(self, "ride_trail_pct", 0) > 0
                if watch and rec.get("cost_lam"):
                    self.log("[garm] RIDE HOLD %s up to %.0f s after the migration, TP %s / SL %s / TRAIL %s vs cost "
                             "%.4f SOL" % (
                        m8, self.ride_hold_s, ("+%.0f%%" % self.ride_tp_pct) if self.ride_tp_pct > 0 else "off",
                        (("-%.0f%%" % self.ride_sl_pct) + (" from +%gs" % self.ride_sl_delay_s
                                                           if getattr(self, "ride_sl_delay_s", 0) > 0 else ""))
                        if self.ride_sl_pct > 0 else "off",
                        ("%.0f%% off peak" % self.ride_trail_pct) if self.ride_trail_pct > 0 else "off",
                        rec["cost_lam"] / 1e9))
                    t_hold = time.time()
                    tpr = self._ride_tp_watch(info, rec, rec.get("tokens"), rec["cost_lam"], self.ride_hold_s,
                                              tok_acct=tok_acct)
                    rec["tp"] = tpr
                    if tpr.get("which") == "closed_outside":
                        rec["exit"] = "closed_outside"
                        rec["sell"] = self._outside_sale(info, tok_acct, t_hold - 5)
                        self.log("[garm] RIDE %s bag sold OUTSIDE grad_arm (dashboard Close?) at +%.1f s into the hold: "
                                 "ending the hold, booking that sale (%s)" % (
                                     m8, tpr["s_to_hit"], rec["sell"].get("found_by") or "sale tx not found"))
                        return
                    if tpr["hit"]:
                        rec["exit"] = tpr["which"]
                        self.log("[garm] RIDE %s HIT %s %+.1f%% at +%.1f s (slot %s, value %s SOL): selling" % (
                            tpr["which"].upper(), m8, tpr.get("hit_pct", tpr.get("last_pct")) or 0.0, tpr["s_to_hit"],
                            tpr.get("hit_slot"), tpr.get("hit_val_sol")))
                    else:
                        rec["exit"] = "hold_backstop"
                        self.log("[garm] RIDE HOLD END %s (best %s%% at %s s, worst %s%% at %s s, last %s%%, %d reads):"
                                 " selling" % (m8, tpr.get("best_pct"), tpr.get("best_s"), tpr.get("worst_pct"),
                                               tpr.get("worst_s"), tpr.get("last_pct"), tpr["reads"]))
                else:
                    if watch:
                        rec["tp"] = {"skipped": "buy cost unreadable"}
                    self.log("[garm] RIDE HOLD %s %.0f s after the migration before selling" % (m8, self.ride_hold_s))
                    t_hold, t_end, zeros = time.time(), self.clock() + self.ride_hold_s, 0
                    step = self.ride_bag_check_s if self.ride_bag_check_s > 0 else self.ride_hold_s
                    while self.clock() < t_end:
                        self.sleep(max(0.0, min(step, t_end - self.clock())))
                        if self.ride_bag_check_s > 0 and self.clock() < t_end:
                            q = self._bag_read(tok_acct)
                            zeros = zeros + 1 if q == 0 else (zeros if q is None else 0)
                            if zeros >= 2:
                                rec["exit"] = "closed_outside"
                                rec["sell"] = self._outside_sale(info, tok_acct, t_hold - 5)
                                self.log("[garm] RIDE %s bag sold OUTSIDE grad_arm during the hold: booking that sale" % m8)
                                return
            rec["sell"] = self._ride_sell(info, tok_acct, self_crank=False)
        else:
            rec["exit"] = "self_crank"
            rec["sell"] = self._ride_sell(info, tok_acct, self_crank=True)

    @rpc_lo
    def _ride_after_trade(self, info, rec):
        """Where our sell sat vs the migration bundle (ride_states needs the confirmed txs: wait first)."""
        try:
            self.sleep(RIDE_SETTLE_S)
            out = {"kind": "garm_ride_after", "curve": info["curve"], "mint": info.get("mint"),
                   "exit": rec.get("exit"), "sell_slot": (rec.get("sell") or {}).get("sell_slot"),
                   "sell_sig": (rec.get("sell") or {}).get("sell_sig")}
            out.update(self.ride_states(info, rec.get("tokens") or 0, 0.0, 0.0))
            if out.get("mig_slot") and out.get("sell_slot"):
                out["sell_after_mig_slots"] = out["sell_slot"] - out["mig_slot"]
            # 12-19 coordinator (trade as the study): the study's universe = no big (>= 5 SOL) buy in the migration
            # slot. A rival's Jito bundle that reverted because we completed first leaves NO trace on chain (Jito
            # drops failed bundles); what is visible: rivals' FAILED curve txs between our landing and the migration.
            out["study_class"] = ("unknown" if not out.get("mig_slot")
                                  else "big" if out.get("big_buy_rode") else "no_big")
            try:
                lo, hi = rec.get("landed_slot"), out.get("mig_slot")
                sigs = self.rpc("getSignaturesForAddress", [info["curve"], {"limit": 100, "commitment": "confirmed"}]) or []
                if lo and hi is None:
                    # 12-19 AspeYeNt: with no migration slot every failed curve tx after our landing counted (bots
                    # keep retrying migrate on the curve), so rival_fails read 100 = the page limit.
                    out["rival_fails_error"] = "no mig_slot: not counted"
                elif lo:
                    fails = [x for x in sigs if x.get("err") and x.get("slot") is not None and lo <= x["slot"] <= hi + 2]
                    out["rival_fails"] = len(fails)
                    out["rival_fail_slots"] = sorted({x["slot"] - lo for x in fails})[:10]
            except Exception as e:      # noqa: BLE001
                out["rival_fails_error"] = repr(e)[:120]
            self.write(out)
        except Exception as e:      # noqa: BLE001
            self.write({"kind": "garm_ride_after", "curve": info["curve"], "error": repr(e)[:200]})
        sig = (rec.get("sell") or {}).get("sell_sig")
        if not sig or (rec.get("sell") or {}).get("on_curve"):
            return
        try:      # 12-17 Jerome: hold-after stats once the longest delay has passed (info only)
            self.sleep(max(HOLD_AFTER_S) + RIDE_SETTLE_S)
            h = hold_after(self.rpc, sig, info.get("mint"), self.b.me, account=self.account)
            h.update({"kind": "garm_ride_hold", "curve": info["curve"], "mint": info.get("mint"),
                      "exit": rec.get("exit"), "true_net_sol": rec.get("true_net_sol"), "v": 3})
            for x in h.get("hold") or []:
                if x.get("gain_sol") is not None and rec.get("true_net_sol") is not None:
                    x["net_if_held_sol"] = round(rec["true_net_sol"] + x["gain_sol"], 6)
            self.write(h)
            self.log("[garm] RIDE HOLD-AFTER %s: %s" % ((info.get("mint") or "")[:8], " | ".join(
                "+%ss %s" % (int(x["d"]), "%+.1f%%" % x["vs_sold_pct"] if x.get("vs_sold_pct") is not None
                             else x.get("err")) for x in h.get("hold") or []) or h.get("hold_error")))
        except Exception as e:      # noqa: BLE001
            self.write({"kind": "garm_ride_hold", "curve": info["curve"], "error": repr(e)[:200]})

    def _crank_result(self, sig):
        for _ in range(10):
            tx = self.rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                                   "commitment": "confirmed"}])
            if tx:
                logs = " ".join((tx.get("meta") or {}).get("logMessages") or []).lower()
                return {"won": "already migrated" not in logs, "fee": (tx.get("meta") or {}).get("fee")}
            self.sleep(1.0)
        return {"won": None}

    # -- factory ------------------------------------------------------------------------------------------------
    @classmethod
    def from_env_arm(cls, fire=False, out="grad-arm.jsonl", log=print):
        os.environ.setdefault("GRAD_SEED_SOL", os.environ.get("GRAD_ARM_SEED_SOL", "85"))
        os.environ.setdefault("GRAD_SLIP_BPS", "2000")
        os.environ.setdefault("GRAD_PRIORITY_MICRO", "2000000")
        p = gp.GradProbe.from_env.__func__(cls, fire=fire, out=out, log=log, slot_now=lambda: int(time.time() / 0.4),
                                           start=False)
        p.sender_swqos_url = sender_url_from_env()      # 12-21: regional Sender (fra default), GRAD_SENDER_URL
        pump_g = gc.parse_pump_global(p.account(gc.pump_global(), "confirmed"))
        if not pump_g:
            raise RuntimeError("pump global unreadable")
        amm_reserved = gc.parse_amm_reserved(p.account(cp.GLOBAL_CONFIG, "confirmed"))
        uva = cp.pda([b"user_volume_accumulator", cp.key(p.b.me)], gc.PUMP)
        pump_g["uva_exists"] = p.account(uva, "confirmed") is not None
        alt, n_alt = None, 0
        if os.path.exists(gc.ALT_FILE):
            table = json.load(open(gc.ALT_FILE)).get("table")
            addrs = gc.parse_alt(p.account(table, "confirmed")) if table else []
            if addrs:
                alt, n_alt = gc.lookup_table(table, addrs), len(addrs)
        if alt is None and fire:
            raise RuntimeError("no lookup table (%s): the txs don't fit without it" % gc.ALT_FILE)
        p.setup(modes=[m.strip() for m in _env("GRAD_MODES", "complete,race").split(",") if m.strip()],
                complete_max_sol=_env("GRAD_COMPLETE_MAX_SOL", 5.0, float),   # 12-17 Jerome: 5 SOL completes
                complete_slip_bps=_env("GRAD_COMPLETE_SLIP_BPS", 500, int), hold_s=_env("GRAD_HOLD_S", 300.0, float),
                reserve_sol=_env("GRAD_RESERVE_SOL", 0.01, float), cu_complete=_env("GRAD_CU_COMPLETE", 600_000, int),
                cu_crank=_env("GRAD_CU_CRANK", 450_000, int), alt=alt, pump_g=pump_g, amm_reserved=amm_reserved,
                split=_env("GRAD_SPLIT", 1, int) == 1, cu_buy=_env("GRAD_CU_BUY", 200_000, int),
                cu_curve=_env("GRAD_CU_CURVE", 200_000, int), min_curve_sol=_env("GRAD_MIN_CURVE_SOL", 60.0, float))
        p.complete_pool_buy = _env("GRAD_COMPLETE_POOL_BUY", 0, int) == 1
        p.prep_sol = max(_env("GRAD_PREP_SOL", PREP_SOL, float), p.complete_max_sol + 0.5)   # prep before complete
        p.touch_race_sol = _env("GRAD_TOUCH_RACE_SOL", TOUCH_RACE_SOL, float)
        p.ride_watch_s = _env("GRAD_RIDE_WATCH_S", RIDE_WATCH_S, float)
        p.ride_wait_s = _env("GRAD_RIDE_WAIT_S", RIDE_WAIT_S, float)
        p.ride_hold_s = _env("GRAD_RIDE_HOLD_S", RIDE_HOLD_S, float)
        p.ride_tp_pct = _env("GRAD_RIDE_TP_PCT", RIDE_TP_PCT, float)
        p.ride_tp_poll_s = _env("GRAD_RIDE_TP_POLL_S", RIDE_TP_POLL_S, float)
        p.ride_sl_pct = _env("GRAD_RIDE_SL_PCT", RIDE_SL_PCT, float)
        p.ride_trail_pct = _env("GRAD_RIDE_TRAIL_PCT", RIDE_TRAIL_PCT, float)
        p.trail_arm_pct = _env("GRAD_TRAIL_ARM_PCT", TRAIL_ARM_PCT, float)
        p.ride_sl_delay_s = _env("GRAD_RIDE_SL_DELAY_S", RIDE_SL_DELAY_S, float)
        p.ride_bag_check_s = _env("GRAD_RIDE_BAG_CHECK_S", RIDE_BAG_CHECK_S, float)
        p.ride_blind_s = _env("GRAD_RIDE_BLIND_S", RIDE_BLIND_S, float)
        p.transfer_s = _env("GRAD_TRANSFER_S", TRANSFER_S, float)
        gap = _env("GRAD_STAKED_RESEND_GAP_S", 0.0, float)
        if gap > 0:
            p.staked_resend_gap_s = gap
        rps = _env("GRAD_RPC_RPS", 0.0, float)
        burst = _env("GRAD_RPC_BURST", 2.0, float)
        p.gate = RateGate(rps, trade_open=p.trade_open, burst=burst) if rps > 0 else None
        p.trade_flag = os.path.join(HERE, TRADE_FLAG)
        log("[garm] RPC gate %s | staked resend gap %s | hold: bag check every %s s (sold outside -> end hold), blind "
            "sell after %s s of failed pool reads | wallet watch every %.0f s | trade flag %s" % (
                "%.1f req/s burst %.0f (open trade first)" % (rps, burst) if rps > 0 else "off",
                ("%.2f s" % gap) if gap > 0 else "off", p.ride_bag_check_s or "off", p.ride_blind_s or "off",
                p.transfer_s, TRADE_FLAG))
        p.ride_bag_wait_s = _env("GRAD_RIDE_BAG_WAIT_S", RIDE_BAG_WAIT_S, float)
        p.bag_left_wait_s = _env("GRAD_BAG_LEFT_WAIT_S", 8.0, float)
        p.ride_min_sol = _env("GRAD_RIDE_MIN_SOL", RIDE_MIN_SOL, float)
        p.ride_fire = _env("GRAD_RIDE_FIRE", 1, int) == 1
        p.ride_headroom_pct = _env("GRAD_RIDE_HEADROOM_PCT", RIDE_HEADROOM_PCT, float)
        p.ride_shred = _env("GRAD_RIDE_SHRED", RIDE_SHRED, int) == 1
        p.ride_shred_cap = _env("GRAD_RIDE_SHRED_CAP", 0, int) == 1
        p.ride_shred_ws = _env("GRAD_RIDE_SHRED_WS", 0, int) == 1
        p.ride_shred_over_sol = _env("GRAD_RIDE_SHRED_OVER_SOL", 0.5, float)
        p.ride_shred_chain = _env("GRAD_RIDE_SHRED_CHAIN", 1, int) == 1
        p.seen_sol = _env("GRAD_SHRED_SEEN_SOL", 2.0, float)
        p.ride_open_wait_s = _env("GRAD_RIDE_OPEN_WAIT_S", 0.0, float)
        p.ride_fast_bail = _env("GRAD_RIDE_FAST_BAIL", 1, int)
        p.ride_fast_read_s = _env("GRAD_RIDE_FAST_READ_S", RIDE_FAST_READ_S, float)
        p.ride_sell_max_s = _env("GRAD_RIDE_SELL_MAX_S", RIDE_SELL_MAX_S, float)
        p.ride_crank_max_s = _env("GRAD_RIDE_CRANK_MAX_S", RIDE_CRANK_MAX_S, float)
        p.ride_max_rts = _env("GRAD_RIDE_MAX_RTS", 0.0, float)
        p.rts_unknown = _env("GRAD_RIDE_RTS_UNKNOWN", "skip")
        p.ride_max_top10 = _env("GRAD_RIDE_MAX_TOP10", 0.0, float)
        p.ride_max_top1 = _env("GRAD_RIDE_MAX_TOP1", 0.0, float)
        p.crew_on = _env("GRAD_CREW", 0, int) == 1
        p.crew_fire = _env("GRAD_CREW_FIRE", 0, int) == 1
        p.crew_paper = _env("GRAD_CREW_PAPER", 1, int) == 1
        p.crew_sol = _env("GRAD_CREW_SOL", CREW_SOL, float)
        p.crew_max_trades = _env("GRAD_CREW_MAX_TRADES", 10, int)
        p.crew_max_loss_sol = _env("GRAD_CREW_MAX_LOSS_SOL", 1.0, float)
        p.crew_rule = _env("GRAD_CREW_RULE", "bundled")
        p.crew_max_rts = _env("GRAD_CREW_MAX_RTS", 0.35, float)
        p.crew_max_top10 = _env("GRAD_CREW_MAX_TOP10", 0.5, float)
        p.crew_big_sol = _env("GRAD_CREW_BIG_SOL", 5.0, float)
        p.crew_max_lag = _env("GRAD_CREW_MAX_LAG_SLOTS", 2, int)
        p.crew_read_wait_s = _env("GRAD_CREW_READ_WAIT_S", 2.0, float)
        p.crew_read_step_s = _env("GRAD_CREW_READ_STEP_S", 0.05, float)
        p.crew_shred_fire = _env("GRAD_CREW_SHRED_FIRE", 0, int) == 1
        p.crew_rearm = _env("GRAD_CREW_REARM", 3, int)
        p.crew_wait_on = _env("GRAD_CREW_WAIT", 1, int) == 1
        p.crew_wait_s = _env("GRAD_CREW_WAIT_S", CREW_WAIT_S, float)
        p.crew_ride_reserve = _env("GRAD_CREW_RIDE_RESERVE", 1, int) == 1
        p.crew_min_buyers = _env("GRAD_CREW_MIN_BUYERS", 3, int)
        p.crew_min_buy_sol = _env("GRAD_CREW_MIN_BUY_SOL", 2.0, float)
        p.crew_slip_bps = _env("GRAD_CREW_SLIP_BPS", 3000, int)
        p.crew_hold_s = _env("GRAD_CREW_HOLD_S", 300.0, float)
        p.crew_sl_pct = _env("GRAD_CREW_SL_PCT", 0.0, float)
        p.crew_trail_pct = _env("GRAD_CREW_TRAIL_PCT", 0.0, float)
        p.crew_tp_pct = _env("GRAD_CREW_TP_PCT", 0.0, float)
        p.crew_sl_delay_s = _env("GRAD_CREW_SL_DELAY_S", p.ride_sl_delay_s, float)
        p.crew_max_top1 = _env("GRAD_CREW_MAX_TOP1", 0.0, float)
        p.crew_flip_pct = _env("GRAD_CREW_FLIP_PCT", 0.0, float)
        p.crew_flip_odds = _env("GRAD_CREW_FLIP_ODDS", 0.5, float)
        p.crew_flip_rearm = _env("GRAD_CREW_FLIP_REARM", 3, int)
        p.crew_hold_age_s = _env("GRAD_CREW_HOLD_AGE_S", CREW_HOLD_AGE_S, float)
        p.crew_hist_fallback = _env("GRAD_CREW_HIST_FALLBACK", 0, int) == 1
        p.crew_poll_s = _env("GRAD_CREW_POLL_S", CREW_POLL_S, float)
        p.set_crew_max_open(_env("GRAD_CREW_MAX_OPEN", 1, int))
        p.crew_rts_fresh = _env("GRAD_CREW_RTS_FRESH", 0, int) == 1
        p.crew_wallets = tuple(w.strip() for w in _env("GRAD_CREW_WALLETS", CREW_WALLETS).split(",") if w.strip())
        if "ride" in p.modes and _env("GRAD_RTS", 1, int) == 1:
            _post = cp.Http(timeout=90.0, strict=True).post   # 12-26: non-2xx raises with its status -> backoff

            def rts_post(url, payload, _post=_post):     # 12-26: history loads take the RateGate's background lane
                if p.gate is not None:     # balance reads (Holders sets _tl.prio) go ahead of history pages
                    tl = getattr(p.rts, "_tl", None) if p.rts is not None else None
                    p.gate.take(hi=False, prio=bool(getattr(tl, "prio", False)))
                return _post(url, payload)
            # 12-31 (Jerome: 'not skipping trades due to loading times'; gradloadmiss: 46 curves since 12-30 skipped only
            # 'rts unknown (history tail)' with 14-19 SOL of trades unread): the tail only read within cap + 1 SOL, so
            # its first read came when a curve hit the cap and had to page everything since the load began (~20 SOL
            # out) while the coin completed. The tail now follows every watched curve from the rts start
            # (GRAD_RTS_TAIL_SOL defaults to GRAD_RTS_START_SOL), so it has caught up long before the cap.
            _rts_start = max(_env("GRAD_RTS_START_SOL", 3.0, float), p.complete_max_sol + 0.5)
            p.rts = grts.Tracker(rts_post, p.rpc_url, lambda c: p.find_mint(c)[0], log=log,
                                 threads=_env("GRAD_RTS_THREADS", grts.THREADS, int),
                                 chunks=_env("GRAD_RTS_CHUNKS", grts.CHUNKS, int),
                                 limit=_env("GRAD_RTS_LIMIT", grts.LIMIT, int),
                                 tail_s=_env("GRAD_RTS_TAIL_S", grts.TAIL_S, float),
                                 tail_sol=max(_env("GRAD_RTS_TAIL_SOL", _rts_start, float), p.complete_max_sol + 1),
                                 path=os.environ.get("GRAD_RTS_DIR", grts.DIR),
                                 active=lambda c: c in p.cstate and not p.cstate[c][1]["complete"],
                                 max_credits=_env("GRAD_RTS_MAX_CREDITS", grts.MAX_CREDITS, int),
                                 day_credits=_env("GRAD_RTS_DAY_CREDITS", grts.DAY_CREDITS, int))
            p.rts.hist_rps = _env("GRAD_RTS_RPS", 2.0, float)    # 12-26: own pace for history calls (0 = off)
            p.rts_start_sol = max(_env("GRAD_RTS_START_SOL", 3.0, float), p.complete_max_sol + 0.5)
            p.holders_mode = _env("GRAD_HOLDERS", "log").strip().lower()
            if p.holders_mode == "bal":     # 12-26 top10 / top1 from real balances on every gated curve
                p.holders_max_age_s = _env("GRAD_HOLDERS_MAX_AGE_S", grts.BAL_MAX_AGE_S, float)
                p.holders_max_age_far_s = _env("GRAD_HOLDERS_MAX_AGE_FAR_S", HOLDERS_MAX_AGE_FAR_S, float)
                _hs = os.environ.get("GRAD_HOLDERS_START_SOL")
                p.holders = grts.Holders(p.rts, log=log, write=p.write, mode="bal",
                                         threads=_env("GRAD_HOLDERS_THREADS", grts.HOLD_THREADS, int),
                                         refresh_s=_env("GRAD_HOLDERS_REFRESH_S", grts.BAL_REFRESH_S, float),
                                         far_s=_env("GRAD_HOLDERS_FAR_S", grts.BAL_FAR_S, float),
                                         max_checks=_env("GRAD_HOLDERS_MAX_CHECKS", grts.BAL_MAX_CHECKS, int),
                                         idle_s=_env("GRAD_HOLDERS_IDLE_S", grts.BAL_IDLE_S, float),
                                         mark_fn=lambda c: Arm._mark(p, c),
                                         compare=False, near_sol=p.complete_max_sol + 1.0,
                                         # 12-26 ~06:20 default = the history start (20 SOL): every watched curve
                                         # has a read before it can jump into range; set = cap + that many SOL
                                         start_sol=(p.complete_max_sol + float(_hs)) if _hs else p.rts_start_sol)
            elif p.holders_mode not in ("off", "log", "live"):
                log("[garm] GRAD_HOLDERS %r unknown: using log" % p.holders_mode)
                p.holders_mode = "log"
            if p.holders_mode in ("log", "live"):
                p.holders = grts.Holders(p.rts, log=log, write=p.write,
                                         threads=_env("GRAD_HOLDERS_THREADS", grts.HOLD_THREADS, int),
                                         pages=_env("GRAD_HOLDERS_PAGES", grts.HOLD_PAGES, int),
                                         refresh_s=_env("GRAD_HOLDERS_REFRESH_S", grts.HOLD_REFRESH_S, float),
                                         max_checks=_env("GRAD_HOLDERS_MAX_CHECKS", grts.HOLD_MAX_CHECKS, int),
                                         compare=_env("GRAD_HOLDERS_COMPARE", 1, int) == 1,
                                         near_sol=p.complete_max_sol + 1.0, start_sol=p.rts_start_sol)
            p.rts_retry = bool(_env("GRAD_RIDE_RTS_RETRY", 1, int))
        p._tpu = None
        if _env("GRAD_TPU", 0, int):                      # 12-22 direct leader send for ride buys (default off)
            if lsend is None or not lsend.HAVE_QUIC:
                log("[garm] GRAD_TPU=1 but aioquic is not installed (~/sv/bin/pip install aioquic): leader send OFF")
            else:
                p._tpu = lsend.from_env(p.rpc_url, slot_hint=lambda: getattr(p, "shred_slot_hi", 0), log=log)
                log("[garm] LEADER SEND ON: ride buys also go over QUIC to the current + next %d leader(s) (unstaked, "
                    "fanout %d, prewarm %d windows); staked + Sender unchanged" % (
                        p._tpu.fanout - 1, p._tpu.fanout, p._tpu.prewarm))
        p.start()
        p.booting = False           # 12-26: from here on RPC retries are short (the run carries on after them)
        p.sweep_rps = _env("GRAD_SWEEP_RPS", SWEEP_RPS, float)
        p.rescue_s = _env("GRAD_RIDE_RESCUE_S", RESCUE_S, float)
        if p.fire:
            p._lanes()                                    # 12-21: warm send lanes from the start
        log("[garm] SEND LANES: staked + %s in parallel, each on its own warm connection (staked getHealth every "
            "%.0f s, Sender /ping every %.0f s)" % (
                (p.sender_swqos_url or "no Sender").split("?")[0], _env("GRAD_WARM_STAKED_S", WARM_STAKED_S, float),
                _env("GRAD_WARM_SENDER_S", WARM_SENDER_S, float)))
        log("[garm] %s | modes %s | complete at <= %.3f SOL left (%s) | lookup table %s (%d addresses) | pool migration "
            "fee %.4f SOL | hold %.0f s | min_out seed %.1f SOL, slip %d bps | skip curves < %.0f SOL" % (
                "ARMED (REAL MONEY)" if p.fire else "DRY RUN (simulates, never sends)", ",".join(p.modes),
                p.complete_max_sol, "curve + crank, no pool buy" if not p.complete_pool_buy else "curve + crank + pool buy",
                "ok" if alt else "NONE", n_alt, pump_g["pool_migration_fee"] / 1e9, p.hold_s,
                p.seed_sol_lam / 1e9, p.slip_bps, p.min_curve_sol))
        if "ride" in p.modes and p.ride_shred_ws:
            log("[garm] RIDE SHRED+WS FIRE (GRAD_RIDE_SHRED_WS 1): a shred buy that takes the curve under %.2f SOL "
                "fires the buy for the whole LAST WS remainder (+%.0f%% headroom, priced on that state) when that "
                "remainder is <= %.2f SOL: completes whether or not the shred buy landed first" % (
                    p.complete_max_sol, p.ride_headroom_pct, p.complete_max_sol + p.ride_shred_over_sol))
        elif "ride" in p.modes and p.ride_shred:
            log("[garm] RIDE SHRED FIRE: %s | curve left open by our buy -> %s" % (
                ("buy asks the tokens %.2f SOL buys on the last WS state (GRAD_RIDE_SHRED_CAP 1): lands even if the "
                 "shred buy didn't" % p.complete_max_sol) if p.ride_shred_cap else
                "buy priced on the predicted post-buy curve: fails 6002 (fee only) if the shred buy didn't land first",
                ("wait up to %.0f s for a completion, then sell back on the curve" % p.ride_open_wait_s)
                if p.ride_open_wait_s > 0 else "sell back on the curve at once"))
        if "ride" in p.modes:
            log("[garm] RIDE CURVE BAIL: %s" % (
                ("FAST: one read at our landing slot, curve open -> curve sell sent at once (read retried up to "
                 "%.1f s while the node catches up)" % p.ride_fast_read_s)
                if p.ride_fast_bail and p.ride_open_wait_s <= 0 else
                ("wait %.0f s for a completion first (GRAD_RIDE_OPEN_WAIT_S)" % p.ride_open_wait_s
                 if p.ride_open_wait_s > 0 else "old path (GRAD_RIDE_FAST_BAIL=0)")))
        if "ride" in p.modes:      # 12-17 Jerome read the gprobe banner's 'landed+N slots' as the ride hold
            log("[garm] RIDE: wait up to %.0f s for a bot migration | HOLD %.0f s after a bot's migration before the "
                "sell (GRAD_RIDE_HOLD_S; self-crank sells at once) | TP %s | STOP LOSS %s | TRAIL %s | pool read every %.2f s | dust "
                "floor %.3f SOL | (the [gprobe] 'sell at landed+N slots' is not used by ride)" % (
                    p.ride_wait_s, p.ride_hold_s,
                    ("+%.0f%% vs buy cost" % p.ride_tp_pct) if p.ride_tp_pct > 0 and p.ride_hold_s > 0 else "off",
                    ("-%.0f%% vs buy cost%s" % (p.ride_sl_pct, (" from +%gs into the hold" % p.ride_sl_delay_s)
                                                if p.ride_sl_delay_s > 0 else ""))
                    if p.ride_sl_pct > 0 and p.ride_hold_s > 0 else "off",
                    ("%.0f%% off the peak (%s)" % (p.ride_trail_pct, Arm._trail_arm_txt(p, p.ride_trail_pct)))
                    if p.ride_trail_pct > 0 and p.ride_hold_s > 0 else "off",
                    p.ride_tp_poll_s, p.ride_min_sol))
        if p.rts is not None:
            log("[garm] RTS (round_trip_share from the curve's whole history): %s | load from <= %.1f SOL left | "
                "cap %s credits/curve (capped -> unknown), %s credits/UTC day | %d threads, %d chunks/curve, "
                "%d txs/page, tail within %.1f SOL after each WS push (>= %.1f s apart) | checkpoints %s" % (
                    ("SKIP ride fires with rts > %.3f (unknown -> %s)" % (p.ride_max_rts, p.rts_unknown)
                     if p.ride_max_rts > 0 else "LOG ONLY (GRAD_RIDE_MAX_RTS 0)")
                    + (" | SKIP top10 >= %.2f" % p.ride_max_top10 if p.ride_max_top10 > 0 else " | top10 LOG ONLY")
                    + (" | SKIP top1 > %.2f" % p.ride_max_top1 if p.ride_max_top1 > 0 else " | top1 LOG ONLY"),
                    p.rts_start_sol,
                    p.rts.max_credits or "no", p.rts.day_credits or "no",
                    p.rts.threads, p.rts.nchunks, p.rts.limit, p.rts.tail_sol, p.rts.tail_s, p.rts.path))
            log("[garm] RTS CHECKS: history calls paced at %s (GRAD_RTS_RPS) | ride rts counts only once a tail read "
                "caught up in this run (else 'rts unknown (history tail)', retry next push) | crew %s" % (
                    ("%.1f/s" % p.rts.hist_rps) if p.rts.hist_rps > 0 else "off",
                    "skips a stale rts (GRAD_CREW_RTS_FRESH 1)" if p.crew_rts_fresh else
                    "uses a stale rts as before, row rts_fresh false (GRAD_CREW_RTS_FRESH 0)"))
        if p.crew_on:
            log("[garm] CREW LATE-FILL GUARD: buy resends stop past migration + %d slots, a later landing is sold at "
                "once (exit late_fill), older pools refused, no-land watched %.0f s" % (p.crew_max_lag, CREW_LATE_WATCH_S))
            log("[garm] CREW WAIT RULE: %s" % (
                ("a watched curve that is not complete waits: no decision until its completing buy is seen (shred "
                 "buy or WS push), then the first migrate attempt in that slot or later fires; unwatched / complete "
                 "curves fire at once; forget after %.0f s" % p.crew_wait_s) if p.crew_wait_on else
                "OFF (GRAD_CREW_WAIT=0): first attempt decides, as before"))
            log("[garm] CREW RE-ARM: a buy that lands 3012 (pool not created = that migrate attempt failed) frees the "
                "curve for its next shred migration, up to %d per curve%s" % (
                    p.crew_rearm, "" if p.crew_rearm > 0 else " (OFF: GRAD_CREW_REARM=0)"))
            log("[garm] CREW GATES: rts <= %s (history) | top10 < %s, top1 <= %s from %s | SL / trail poll %.2f s "
                "(ride %.2f s, shared GRAD_RPC_RPS) | dashboard Close ends the hold | bag rescued after a trade error" % (
                    p.crew_max_rts or "off", p.crew_max_top10 or "off", p.crew_max_top1 or "off",
                    ("BALANCES (newest read before the migration, <= %.0f s old%s)" % (
                        p.crew_hold_age_s, "; else history" if p.crew_hist_fallback else "; else skip"))
                    if (p.holders is not None and p.holders_mode == "bal") else "HISTORY",
                    p.crew_poll_s, p.ride_tp_poll_s))
            log("[garm] CREW COIN FLIP: %s" % (
                ("coins whose every miss is within %g%% of its cut (rts / top1 up to cut x %.2f, top10 from cut to "
                 "cut x %.2f) buy on a %.0f%% flip, a new flip on every decision incl. after a 3012 re-arm "
                 "(GRAD_CREW_FLIP_PCT / GRAD_CREW_FLIP_ODDS); a 'no' on an attempt that made no pool frees the coin, up "
                 "to %d per coin (GRAD_CREW_FLIP_REARM)" % (
                     p.crew_flip_pct, 1 + p.crew_flip_pct / 100, 1 + p.crew_flip_pct / 100, 100 * p.crew_flip_odds,
                     p.crew_flip_rearm))
                if p.crew_flip_pct > 0 else "off (GRAD_CREW_FLIP_PCT=0)"))
            log("[garm] CREW tester: %s %.3f SOL on the pool after a migration (rule %s; gates rts <= %s, top10 < %s, "
                "skip pool in >= %.1f SOL, read <= +%d slots%s), max %d trades / %.2f SOL loss, slip %d bps | exit: "
                "hold %.0f s from landing, SL %s, trail %s, TP %s | paper on untraded matches %s | max %d tester bags open "
                "(GRAD_CREW_MAX_OPEN), one per coin | OWN slots (never block "
                "a ride fire), skip unless the wallet keeps the ride's full-cap need %s after the tester buy" % (
                    "ARMED" if (p.fire and p.crew_fire) else "DRY (GRAD_CREW_FIRE=1 + --fire to arm)", p.crew_sol,
                    p.crew_rule, p.crew_max_rts or "off", p.crew_max_top10 or "off", p.crew_big_sol, p.crew_max_lag,
                    " | SHRED FIRE: no pool read, min_out fails on a pool buy >= big ahead" if p.crew_shred_fire else "",
                    p.crew_max_trades, p.crew_max_loss_sol, p.crew_slip_bps, p.crew_hold_s,
                    ("%.0f%% from +%gs" % (p.crew_sl_pct, p.crew_sl_delay_s)) if p.crew_sl_pct > 0 else "off",
                    ("%.0f%% (%s)" % (p.crew_trail_pct, Arm._trail_arm_txt(p, p.crew_trail_pct)))
                    if p.crew_trail_pct > 0 else "off",
                    ("+%.0f%%" % p.crew_tp_pct) if p.crew_tp_pct > 0 else "off", "on" if p.crew_paper else "off",
                    p.crew_max_open,
                    ("%.3f SOL" % p._ride_full_need()) if (p.crew_ride_reserve and "ride" in p.modes and p.ride_fire) else "(off)"))
        if "ride" in p.modes and p.fire and not p.ride_fire:
            log("[garm] RIDE MEASURE ONLY (GRAD_RIDE_FIRE=0): ride triggers are gated and logged as skips "
                "'ride measure only', no ride buy is sent; the bundle tester is unaffected")
        log("[garm] mayhem reserved recipients: pump %d, amm %d | pump user_volume_accumulator %s" % (
            len(pump_g["reserved_recipients"]), len(amm_reserved),
            "exists" if pump_g["uva_exists"] else "missing (complete txs init it)"))
        log("[garm] curve buy: %s (buyback recipients %d, buyback %s bps)" % (
            "buy_v2" if pump_g.get("buyback_recipients") else "legacy buy (no buyback recipients in Global!)",
            len(pump_g.get("buyback_recipients") or []), pump_g.get("buyback_bps")))
        return p


def run(fire, out, log=print, stop=None):  # pragma: no cover - box I/O
    import dip_feed  # type: ignore
    p = Arm.from_env_arm(fire=fire, out=out, log=log)
    if gblk is not None:
        p.blocks = gblk.Watcher(HERE, log=log)
        p.blocks.start(stop)
        log("[garm] BLOCK LIST: %s (reread every %.1f s; checked before every buy, never before a sell) | %d coin(s) "
            "blocked now" % (p.blocks.path, gblk.POLL_S, len(p.blocks.entries)))
    else:
        log("[garm] WARNING: grad_blocks.py not beside grad_arm.py: the dashboard Block button has no effect")
    threading.Thread(target=p.prep_worker, daemon=True, name="garm-prep").start()
    port = _env("GRAD_SHRED_PORT", SHRED_PORT_DEFAULT, int)
    if port:
        threading.Thread(target=p.shred_listener, args=(port,), daemon=True, name="garm-shred").start()
    else:
        log("[garm] shred trigger OFF (GRAD_SHRED_PORT=0): WS pushes only")
    url = dip_feed.ws_url_from_env()
    nb = _env("GRAD_NEAR_BYTE29", NEAR_BYTE29, int)
    wfile = os.environ.get("GRAD_WATCH_FILE", WATCH_FILE)
    win = window_sol(nb)
    log("[garm] watch window: curves < ~%.1f SOL from completion (byte29 < %d) | prep-ahead <= %.1f SOL | CPI touch "
        "race <= %.2f SOL left | watched list %s" % (win, nb, p.prep_sol, p.touch_race_sol, wfile or "OFF"))
    if p.complete_max_sol + 0.5 > win:
        log("[garm] WARNING: GRAD_COMPLETE_MAX_SOL %.2f is outside the WS window (~%.1f SOL): raise GRAD_NEAR_BYTE29 "
            "to >= %d" % (p.complete_max_sol, win, near_byte29_for(p.complete_max_sol + 1.0)))
    if p.rts is not None:
        p.rts.start()
    if p.holders is not None and p.holders_mode == "bal":
        p.holders.start()
        log("[garm] TOP HOLDERS FROM BALANCES (GRAD_HOLDERS=bal): top10 / top1 for the gate = 20 largest token accounts "
            "by owner, curve excluded (history figures kept as top10_hist / top1_hist) | reads from <= %.1f SOL left, "
            "after a buy every %.0f s within %.1f SOL / every %.0f s above, idle every %.0f s (max %d per curve), ahead of "
            "history pages | as read if <= %.0f s old, up to %.0f s with tokens bought since added to top10 + top1, else "
            "'top10 unknown (balances ...)' + retry next push | capped / budget curves not read | owners cached" % (
                p.holders.start_sol, p.holders.refresh_s, p.holders.near_sol, p.holders.far_s, p.holders.idle_s,
                p.holders.max_checks, p.holders_max_age_s, p.holders_max_age_far_s))
    elif p.holders is not None:
        p.holders.start()
        log("[garm] HOLDER CHECK (capped curves): %s | top-20 token accounts by owner (curve excluded) -> top10 / "
            "top1, holder RTS from each holder's token-account history (<= %d pages of 100, stops at bought+sold) | "
            "first check at <= %.1f SOL left, refresh every %.0f s within %.1f SOL (max %d) | compare on uncapped "
            "curves %s | ~2 + 10 per holder page credits per check" % (
                "LIVE: replaces top10 / top1 / rts for capped curves" if p.holders_mode == "live"
                else "LOG ONLY (hold_* fields + hold_would on rows, gate unchanged)", p.holders.pages,
                p.holders.start_sol, p.holders.refresh_s, p.holders.near_sol, p.holders.max_checks,
                "ON (once each, within %.1f SOL)" % p.holders.near_sol if p.holders.compare else "off"))
    sweep_s = _env("GRAD_SWEEP_S", SWEEP_S, float)
    p.sweep_max = _env("GRAD_SWEEP_MAX", SWEEP_MAX, int)
    p.sweep_max_curve_sol = _env("GRAD_SWEEP_MAX_CURVE_SOL", MAX_CURVE_SOL, float)
    p.sweep_max_pages = _env("GRAD_SWEEP_MAX_PAGES", 20000, int)
    sweep_rts = _env("GRAD_SWEEP_RTS_SOL", p.rts_start_sol, float)
    threading.Thread(target=p.flag_loop, args=(stop,), daemon=True, name="garm-flag").start()
    rpc_prev, _ = p.rpc_minute(None)
    if p.fire:
        threading.Thread(target=p.transfer_loop, args=(p.transfer_s, stop), daemon=True, name="garm-transfer").start()
        log("[garm] wallet watch: every %.0f s between trades; a change >= %.2f SOL is booked as a transfer "
            "(garm_transfer), not P&L, and moves the loss cap base" % (p.transfer_s, TRANSFER_MIN_SOL))
    if _env("GRAD_SWEEP", 1, int):
        log("[garm] SWEEP: every open curve in the window read at start%s (idle curves never get a WS push; "
            "one scan ~3,500 pages) | seed max %d | rts preload <= %.1f SOL left (GRAD_SWEEP_RTS_SOL) | "
            "no trade without a real push" % (
                (" + every %.0f s (changed since the last full scan)" % sweep_s) if sweep_s > 0 else " only",
                p.sweep_max, sweep_rts))
        threading.Thread(target=p.sweep_loop, args=(nb, sweep_s, stop, sweep_rts), daemon=True,
                         name="garm-sweep").start()
    else:
        log("[garm] sweep OFF (GRAD_SWEEP=0): idle curves are seen only on their next trade")
    n, t_sum, t_w = 0, time.time(), 0.0
    while not (stop and stop.is_set()):
        try:
            ws = dip_feed.ws_connect(url)
            for f in gcv.subscribe_frames(nb):
                ws.send(json.dumps(f))
            log("[garm] subscribed %d filters (curves < ~%.1f SOL from completion)" % (nb, win))
            while not (stop and stop.is_set()):
                txt = ws.recv(5.0)
                if txt is not None:
                    msg = json.loads(txt)
                    if "error" in msg:
                        log("[garm] ws error %s" % msg["error"])
                    push = gcv.parse_push(msg)
                    if push:
                        n += 1
                        p.on_curve(*push)
                if wfile and time.time() - t_w >= 0.5:
                    t_w = time.time()
                    try:
                        p.write_watched(wfile)
                    except OSError as e:
                        log("[garm] watched list write failed: %r" % (e,))
                if time.time() - t_sum >= 60:
                    log("[garm] %s pushes %d | curves %d | fired complete %d race %d (shred %d) | trades %d | "
                        "queue %d | shred msgs %d curve buys %d watched %d covers %d migs %d bad %d | CPI touches %d watched %d "
                        "| watching %d" % (
                            time.strftime("%H:%M:%S", time.gmtime()), n, len(p.curves),
                            sum(1 for k in p.fired if k[1] == "complete"),
                            sum(1 for k in p.fired if k[1] in ("race", "race_touch")),
                            len(p.shred_fired), p.trades, p.q.qsize(), p.sn["recv"], p.sn["cb"], p.sn["cb_watched"],
                            p.sn["covers"], p.sn["mig"], p.sn["bad"], p.sn.get("touch", 0),
                            p.sn.get("touch_watched", 0), len(p._w_last or [])))
                    if p.crew_on:
                        log("[garm] crew: migrations checked %d, matches (%s) %d, gate skips %d, pool skips %d, "
                            "trades %d, crew net %+.4f SOL" % (
                                p.sn.get("crew_mig", 0), p.crew_rule, p.sn.get("crew_match", 0),
                                p.sn.get("crew_gate_skip", 0), p.sn.get("crew_pool_skip", 0), p.crew_trades,
                                p.crew_net_sol))
                    if getattr(p, "_tpu", None) is not None:
                        log("[garm] tpu: %s" % json.dumps(p._tpu.status()))
                    if p.rts is not None:
                        log("[garm] rts history: %s | credits %d (UTC day %d of %s) calls %d errors %d" % (
                            " ".join("%s %d" % kv for kv in sorted(p.rts.stats().items())) or "none",
                            p.rts.credits, p.rts.day_used, p.rts.day_credits or "no cap", p.rts.calls, p.rts.errors))
                    rpc_prev, row = p.rpc_minute(rpc_prev)
                    if row:
                        log("[garm] rpc last min: %d requests (%.2f/s) | HTTP %s | gate hi %s lo %s | history calls %d "
                            "errors %d %s | credits(history) %d" % (
                                row["requests"], row["rps"], row["http"] or "-", row["gate_hi"], row["gate_lo"],
                                row["rts_calls"], row["rts_errors"], row["rts_err_kinds"] or "", row["rts_credits"]))
                        try:
                            with open(os.path.join(HERE, RPC_MIN_FILE), "a") as fh:
                                fh.write(json.dumps(row) + "\n")
                        except OSError:
                            pass
                    t_sum = time.time()
        except Exception as e:      # noqa: BLE001
            log("[garm] ws dropped: %r; reconnect in 3 s" % (e,))
            time.sleep(3)


def holdafter_cli(path, out=print, p=None, write=True):  # pragma: no cover - box I/O
    """12-17 Jerome: hold-after stats for ride trades already sold on the pool (rows logged before the live hook):
    every garm_trade ride row with a pool sell and no garm_ride_hold row yet; rows appended to the same file."""
    p = p or gp.GradProbe.from_env(start=False)
    trades, done = [], set()
    for line in open(path):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == "garm_trade" and r.get("ride"):
            trades.append(r)
        elif r.get("kind") == "garm_ride_hold" and r.get("sell_sig") and r.get("v", 1) >= 3:
            done.add(r["sell_sig"])     # v1/v2 rows (12-17 paging / frozen-count bugs) are redone
    for r in trades:
        sell = r.get("sell") or {}
        sig = sell.get("sell_sig")
        if not sig or sell.get("on_curve") or sig in done:
            continue
        h = hold_after(p.rpc, sig, r.get("mint"), p.b.me, account=p.account)
        h.update({"kind": "garm_ride_hold", "curve": r.get("curve"), "mint": r.get("mint"), "exit": r.get("exit"),
                  "true_net_sol": r.get("true_net_sol"), "backfill": True, "v": 3})
        for x in h.get("hold") or []:
            if x.get("gain_sol") is not None and r.get("true_net_sol") is not None:
                x["net_if_held_sol"] = round(r["true_net_sol"] + x["gain_sol"], 6)
        h["v"] = 3
        out("%s pool %s exit %s net %s | pool paid %s = pool fees %s + bag %s; we got %s (tips %s, unexplained %s);"
            " boost %s; counted %s pages%s | %s" % (
            (r.get("mint") or "")[:8], h.get("pool"), r.get("exit"), r.get("true_net_sol"), h.get("pool_paid_sol"),
            h.get("pool_fee_sol"), h.get("bag_gross_sol"), h.get("sold_sol"), h.get("tips_sol"),
            h.get("unexplained_sol"), h.get("boost_sol"), h.get("count_pages"),
            "" if h.get("count_complete", True) else " (INCOMPLETE)", h.get("hold_error") or " | ".join(
                "+%ss %s (net if held %s, %s txs)" % (int(x["d"]), "%+.1f%%" % x["vs_sold_pct"]
                                                     if x.get("vs_sold_pct") is not None else x.get("err"),
                                                     x.get("net_if_held_sol"), x.get("txs_since"))
                for x in h.get("hold") or [])))
        if write:
            with open(path, "a") as f:
                f.write(json.dumps(h) + "\n")


def gt_minutes(pool, bt_hi, http_get=None):
    """GeckoTerminal 1-minute candles of the pool up to bt_hi (free API, base priced in the quote token): {ts: close}."""
    import urllib.request
    url = ("https://api.geckoterminal.com/api/v2/networks/solana/pools/%s/ohlcv/minute?aggregate=1&limit=60"
           "&currency=token&token=base&before_timestamp=%d" % (pool, int(bt_hi)))
    if http_get:
        js = http_get(url)
    else:
        req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"})
        js = json.loads(urllib.request.urlopen(req, timeout=20).read())
    lst = (((js or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    return {int(x[0]): float(x[4]) for x in lst}


def gt_compare(h, closes):
    """Our hold-after % per delay next to GeckoTerminal: close of the candle holding the sell -> close of the
    candle holding sell + delay (minute candles: only delays >= 60 s mean much)."""
    bt0 = h.get("sell_bt")
    if not bt0 or not closes:
        return []

    def close_at(t):
        ks = [k for k in closes if k <= t]
        return closes[max(ks)] if ks else None
    c0 = close_at(bt0)
    rows = []
    for x in h.get("hold") or []:
        c = close_at(bt0 + x["d"])
        rows.append({"d": x["d"], "ours_pct": x.get("vs_sold_pct"),
                     "gt_pct": round(100 * (c / c0 - 1), 2) if c and c0 else None,
                     "our_px": x.get("spot_px"), "gt_px": c})
    return rows


def gtcheck_cli(path, out=print):  # pragma: no cover - network
    """12-17 coordinator: second source for the hold-after numbers. For each v3 garm_ride_hold row: GT minute
    closes vs our per-delay %. Prices differ in level (GT = trade prices, ours = reserves incl. boost)."""
    rows = {}
    for line in open(path):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == "garm_ride_hold" and r.get("v", 1) >= 3 and r.get("pool"):
            rows[r.get("sell_sig")] = r
    for h in rows.values():
        try:
            closes = gt_minutes(h["pool"], h["sell_bt"] + max(x["d"] for x in h["hold"]) + 60)
        except Exception as e:      # noqa: BLE001
            out("%s GT error %r" % ((h.get("mint") or "")[:8], e))
            continue
        out("%s pool %s sell px ours %s | GT candles %d | %s" % (
            (h.get("mint") or "")[:8], h["pool"], h.get("spot_px_sell"), len(closes), " | ".join(
                "+%ss ours %s GT %s" % (int(c["d"]), "%+.1f%%" % c["ours_pct"] if c["ours_pct"] is not None else "-",
                                       "%+.1f%%" % c["gt_pct"] if c["gt_pct"] is not None else "-")
                for c in gt_compare(h, closes))))
        time.sleep(2.5)            # GT free tier ~30 calls/min


def hold_summary(rows, out, med):
    """Summary block for garm_ride_hold rows."""
    last = {}
    for r in rows:                      # v1 rows (12-17 paging bug) dropped; newest row per sell
        if r.get("v", 1) >= 3:
            last[r.get("sell_sig") or id(r)] = r
    rows = list(last.values())
    ok = [r for r in rows if r.get("hold")]
    out("\n== ride HOLD-AFTER (bag priced into the pool later, our sell undone; estimate): %d trades, %d errors" % (
        len(ok), len(rows) - len(ok)))
    if not ok:
        return
    out("   actual net SOL sum %+.4f" % sum(r.get("true_net_sol") or 0 for r in ok))
    ds = sorted({x["d"] for r in ok for x in r["hold"]})
    for d in ds:
        xs = [x for r in ok for x in r["hold"] if x["d"] == d and x.get("vs_sold_pct") is not None]
        if not xs:
            continue
        out("   +%4ss: n %d, vs our sell med %+.1f%% mean %+.1f%%, better %d/%d, net if held sum %+.4f SOL" % (
            int(d), len(xs), med([x["vs_sold_pct"] for x in xs]),
            sum(x["vs_sold_pct"] for x in xs) / len(xs), sum(1 for x in xs if x["vs_sold_pct"] > 0), len(xs),
            sum(x.get("net_if_held_sol") or 0 for x in xs)))


def slotpos_cli(path, n=5, out=print, p=None):  # pragma: no cover - box I/O
    """Last n garm_after rows with a migration slot: find the migration tx on the curve, then slot_position."""
    p = p or gp.GradProbe.from_env(start=False)
    trig = {}
    rows = []
    for line in open(path):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == "garm":
            trig[(r["curve"], r["mode"])] = r
        if r.get("kind") == "garm_after" and r.get("mig_slot"):
            rows.append(r)
    for r in rows[-n:]:
        sig = r.get("mig_sig")
        if not sig:      # old rows: the migration = the curve's successful tx in mig_slot that touched the pool
            for s in p.rpc("getSignaturesForAddress", [r["curve"], {"limit": 1000, "commitment": "confirmed"}]) or []:
                if s.get("slot") == r["mig_slot"] and not s.get("err"):
                    tx = p.rpc("getTransaction", [s["signature"], {"encoding": "json", "commitment": "confirmed",
                                                                   "maxSupportedTransactionVersion": 1}]) or {}
                    keys = (tx.get("transaction") or {}).get("message", {}).get("accountKeys") or []
                    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
                    if r["pool"] in keys + la.get("writable", []) + la.get("readonly", []):
                        sig = s["signature"]
                        break
        res = slot_position(p.rpc, r["curve"], sig, r["mig_slot"]) if sig else {"error": "migration tx not found"}
        t = trig.get((r["curve"], r["mode"])) or {}
        if res.get("complete_slot") is not None and t.get("slot") is not None:
            res["push_lag_slots"] = t["slot"] - res["complete_slot"]
        out("%s %s mig %s | %s" % (r["mode"], (r.get("mint") or "")[:8], (sig or "")[:12], json.dumps(res)))


def shred_summary(trig, lags, smigs, out, med):
    """12-17 shred trigger: how many race triggers came from shreds vs WS, how early, and what it missed."""
    sh = [r for r in trig if r.get("trigger") == "shred"]
    ws = [r for r in trig if r.get("mode") == "race" and r.get("trigger") == "ws"]
    if not (sh or lags or smigs):
        return
    out("shred trigger: complete fired from shreds %d, from WS %d" % (
        sum(1 for r in sh if r.get("mode") == "complete"),
        sum(1 for r in trig if r.get("mode") == "complete" and r.get("trigger") == "ws")))
    sh_all, sh = sh, [r for r in sh if r.get("mode") == "race"]
    out("shred trigger: race fired from shreds %d, from WS %d | shred pos in slot med %s, ms into slot med %s, "
        "forward ms med %s, signed ms med %s" % (
            len(sh), len(ws), med([r.get("shred_pos") for r in sh]), med([r.get("shred_ms") for r in sh]),
            med([r.get("ms_fwd") for r in sh]), med([r.get("ms_signed") for r in sh])))
    if lags:
        hit = [r for r in lags if r.get("shred_fired")]
        out("   curves seen complete on WS %d: shred fired first %d (WS push %s ms later, med), missed %d "
            "(of those, shred buys seen 0: %d = completing buy not top-level / not forwarded)" % (
                len(lags), len(hit), med([r.get("ms_after_shred") for r in hit]), len(lags) - len(hit),
                sum(1 for r in lags if not r.get("shred_fired") and not r.get("shred_buys_seen"))))
        miss = [r for r in lags if not r.get("shred_fired")]
        if miss and any("first_push_slot" in r for r in miss):
            out("   missed, why: first WS push already complete (curve jumped past the watch window) %d | completing "
                "buy top-level in shreds but curve unwatched %d | CPI touches seen %d | nothing in shreds %d" % (
                    sum(1 for r in miss if r.get("first_push_slot") is not None
                        and r.get("first_push_slot") >= r.get("ws_slot", 0)),
                    sum(1 for r in miss if r.get("unwatched_cb")), sum(1 for r in miss if r.get("touches")),
                    sum(1 for r in miss if not (r.get("unwatched_cb") or r.get("touches") or r.get("shred_buys_seen")))))
        tch = [r for r in trig if r.get("trigger") == "touch"]
        if tch:
            infra = ("ComputeBudget", "Tokenkeg", "TokenzQd", "ATokenGP", "11111111", "Memo")
            progs = Counter(next((p for p in (r.get("touch_progs") or []) if not p.startswith(infra)), "none")
                            for r in tch)     # first non-infra program = the router (12-17: Tokenkeg was shown)
            out("   race fired on CPI touches %d (speculative), shred pos med %s, ms into slot med %s | top program: %s"
                % (len(tch), med([r.get("shred_pos") for r in tch]), med([r.get("shred_ms") for r in tch]),
                   ", ".join("%s %d" % (k[:8], v) for k, v in progs.most_common(4))))
    if smigs:
        f = [r for r in smigs if r.get("we_fired")]
        out("   migrations seen in shreds on watched curves %d: after our shred trigger %d, slots later med %s, "
            "ms later med %s" % (len(smigs), len(f), med([r.get("slots_after_our_trigger") for r in f]),
                                 med([r.get("ms_after_our_trigger") for r in f])))


def ride_summary(rides, trig, out, med):
    """12-17 ride (dry): complete with a plain buy, never crank, sell the moment a bot migrates."""
    out("\n== ride (DRY: complete with a plain buy, no crank, sell right after the migration): %d triggers, %d "
        "priced rows" % (len(trig), len(rides)))
    sk = Counter(r.get("skip") for r in trig if r.get("skip"))
    if sk:
        out("   skipped: " + ", ".join("%s %d" % kv for kv in sk.most_common(5)))
    rt = [r for r in trig if "rts_state" in r]
    if rt:      # 12-19 live round_trip_share (gradfilter lead <= ~0.30)
        ready = [r["rts"] for r in rt if r.get("rts") is not None]
        out("   rts (round_trip_share at the trigger): ready %d of %d | median %s | <= 0.30: %d | history time "
            "median %s s | states %s" % (len(ready), len(rt), round(med(ready), 3) if ready else None,
                                         sum(1 for x in ready if x <= 0.30), med([r.get("rts_hist_s") for r in rt]),
                                         dict(Counter(r.get("rts_state") for r in rt))))
    mig = [r for r in rides if r.get("migrated")]
    out("   migration came within %.0f s: %d of %d | seen by %s" % (
        max([r.get("watch_s") or 0 for r in rides] or [0]), len(mig), len(rides),
        dict(Counter((r.get("mig_seen") or {}).get("by") for r in mig))))
    lag = [(r.get("mig_seen") or {}).get("ms_after_trigger") for r in mig]
    out("   trigger -> migration seen: median %s s, max %s s | outside completion -> migration: median %s slots "
        "(0 = same slot), max %s" % (
            round(med(lag) / 1000, 1) if med(lag) is not None else None,
            round(max([x for x in lag if x is not None] or [0]) / 1000, 1),
            med([r.get("complete_to_mig_slots") for r in mig]),
            max([r.get("complete_to_mig_slots") or 0 for r in mig] or [0])))
    # 12-17 Jerome: arming needs the MECHANICS confirmed (not profit): trigger, migration seen right, big buys read
    out("   MECHANICS CHECKS")
    sims = Counter("OK" if not (r.get("sim") or {}).get("err") else json.dumps((r.get("sim") or {}).get("err"))[:50]
                   for r in trig if r.get("sim"))
    out("   1 trigger: %d fired, curve tx sim %s" % (len(trig), dict(sims)))
    sh = [r for r in mig if (r.get("mig_seen") or {}).get("by") == "shred"]
    ok_slot = [r for r in sh if (r.get("mig_seen") or {}).get("slot") == r.get("mig_slot")]
    ok_pay = [r for r in sh if (r.get("mig_seen") or {}).get("payer") == r.get("mig_payer")]
    out("   2 migration seen: in shreds %d, only by pool poll %d, never %d | shred slot == on-chain migration slot "
        "%d of %d, payer == on-chain migrator %d | shred ms into slot median %s, position in slot median %s" % (
            len(sh), len(mig) - len(sh), len(rides) - len(mig), len(ok_slot), len(sh), len(ok_pay),
            med([(r.get("mig_seen") or {}).get("ms") for r in sh]), med([(r.get("mig_seen") or {}).get("pos") for r in sh])))
    big = [r for r in mig if (r.get("big_buy_sol") or 0) > 0]
    out("   3 big buy (>= %.0f SOL in the migration's contiguous bundle, read on chain after the fact): %d of %d "
        "migrations, sizes %s" % (BIG_BUY_SOL, len(big), len(mig), [r.get("big_buy_sol") for r in big][-10:]))
    out("   4 where our sell lands: we send on the shred migration; best = right behind its bundle (same slot), "
        "worst = next slot. Net shown below for both. Exit rule: sell at once either way (no waiting for a buy)")
    nb = [r for r in rides if r.get("bag_src") == "est"]
    if nb:
        out("   bag from the curve maths (curve sim failed) in %d rows" % len(nb))

    def block(name, rows):
        if not rows:
            return
        big = [r for r in rows if (r.get("big_buy_sol") or 0) > 0]
        out("   %s n %d | big buy in the migration's bundle %d (median %s SOL)" % (
            name, len(rows), len(big), med([r.get("big_buy_sol") for r in big])))
        for k, lab in (("open", "sold at the opening state (nobody behind the migration)"),
                       ("bundle", "sold right behind the migration's bundle (best case)"),
                       ("slot_end", "sold in the next slot (after every tx of the migration slot)")):
            xs = [r.get("net_%s_pct" % k) for r in rows if r.get("net_%s_pct" % k) is not None]
            ss = [r.get("net_%s_sol" % k) for r in rows if r.get("net_%s_sol" % k) is not None]
            if xs:
                out("      %-62s median %+.2f%% mean %+.2f%% win %d%% | SOL sum %+.4f" % (
                    lab, statistics.median(xs), statistics.mean(xs), round(100 * sum(1 for x in xs if x > 0) / len(xs)),
                    sum(ss)))
    block("ALL migrated", mig)
    block("outside completer NOT in the migration's bundle (closest to what happens after OUR completion)",
          [r for r in mig if r.get("completer_bundled") is False])
    block("outside completer bundled with the migration (dry says little: their bundle fails if we complete)",
          [r for r in mig if r.get("completer_bundled")])
    for r in mig[-6:]:
        out("   %s lag %s slots | migrator %s | bundle %s | next-slot first %s | net open %s / bundle %s / slot_end %s %%" % (
            (r.get("mint") or "")[:8], r.get("complete_to_mig_slots"), (r.get("mig_payer") or "")[:6],
            [(b.get("idx_after_mig"), b.get("sol_in")) for b in r.get("bundle_txs") or []],
            (r.get("next_slot_first") or {}).get("sol_in"), r.get("net_open_pct"), r.get("net_bundle_pct"),
            r.get("net_slot_end_pct")))


def summarize(path, out=print):
    trig, after, resims, lags, smigs, ffs, rides = [], {}, [], [], [], [], []
    holds = []
    for line in open(path):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == "garm_ws_lag":
            lags.append(r)
        elif r.get("kind") == "garm_shred_mig":
            smigs.append(r)
        elif r.get("kind") == "garm_false_fire":
            ffs.append(r)
        elif r.get("kind") == "garm_ride_hold":
            holds.append(r)
        elif r.get("kind") in ("garm", "garm_trade"):
            trig.append(r)
        elif r.get("kind") == "garm_resim":
            resims.append(r)
        elif r.get("kind") == "garm_after":
            after[(r["curve"], r["mode"])] = r
        elif r.get("kind") == "garm_ride":
            rides.append(r)
    if not trig:
        out("no trigger rows")
        return

    def med(xs):
        xs = [x for x in xs if x is not None]
        return round(statistics.median(xs), 4) if xs else None
    span = (trig[-1]["t"] - trig[0]["t"]) / 3600 if len(trig) > 1 else 0
    out("triggers %d over %.1f h" % (len(trig), span))
    shred_summary(trig, lags, smigs, out, med)
    if ffs:
        out("   false shred fires released (curve still not complete %d+ slots later): %d | %s" % (
            FALSE_FIRE_SLOTS, len(ffs), ", ".join("%s %d" % kv for kv in Counter(
                "%s/%s" % (r.get("mode"), r.get("trigger")) for r in ffs).most_common())))
    for mode in ("complete", "race"):
        rs = [r for r in trig if r["mode"] == mode]
        if not rs:
            continue
        skips = {}
        for r in rs:
            if r.get("skip") and r.get("skip") != "not armed":
                skips[r["skip"][:40]] = skips.get(r["skip"][:40], 0) + 1
        sims = [r["sim"] for r in rs if isinstance(r.get("sim"), dict) and "err" in r["sim"]]
        ok = [s for s in sims if not s["err"]]
        errs = {}
        for s in sims:
            if s["err"]:
                k = json.dumps(s["err"])[:60]
                errs[k] = errs.get(k, 0) + 1
        out("\n== %s: %d triggers, %d simulated, %d sim OK; pool already existed %d" % (
            mode, len(rs), len(sims), len(ok), sum(1 for r in rs if r.get("pool_existed"))))
        # 12-17 box: 10 complete + 6 race triggers, 0 simulated, nothing said why: exceptions land in rec['error']
        # (trigger path) or sim['error'] (sim call), neither was printed
        ex = Counter((r.get("error") or (r.get("sim") or {}).get("error") or "")[:90] for r in rs
                     if r.get("error") or (isinstance(r.get("sim"), dict) and r["sim"].get("error")))
        if ex:
            out("   EXCEPTIONS (no sim): " + " | ".join("%s x%d" % kv for kv in ex.most_common(4)))
        if skips:
            out("   skipped: " + ", ".join("%s %d" % kv for kv in sorted(skips.items(), key=lambda kv: -kv[1])))
        for k, v in sorted(errs.items(), key=lambda kv: -kv[1])[:6]:
            out("   sim err %s: %d" % (k, v))
        # which account an Anchor error names, and errors by coin kind (mayhem / cashback)
        acct, kind = {}, {}
        for r in rs:
            s = r.get("sim") or {}
            if not s.get("err"):
                continue
            for ln in s.get("logs") or []:
                if "caused by account:" in ln:
                    a = ln.split("caused by account:")[1].split(".")[0].strip()
                    acct[a] = acct.get(a, 0) + 1
            k = "%s / %s" % ("mayhem" if r.get("mayhem") else "normal", "cashback" if r.get("cashback") else "-")
            kind.setdefault(k, {})
            e = json.dumps(s["err"])[:40]
            kind[k][e] = kind[k].get(e, 0) + 1
        if acct:
            out("   anchor error account: " + ", ".join("%s %d" % kv for kv in sorted(acct.items(), key=lambda kv: -kv[1])))
        for k, d in sorted(kind.items()):
            out("   %s: %s" % (k, ", ".join("%s %d" % kv for kv in sorted(d.items(), key=lambda kv: -kv[1]))))
        lags = [after[(r["curve"], mode)].get("mig_lag_slots") for r in rs if (r["curve"], mode) in after]
        lags = [x for x in lags if x is not None]
        if lags:
            b = {"<0": 0, "0": 0, "1": 0, "2": 0, "3+": 0}
            for x in lags:
                b["<0" if x < 0 else str(x) if x <= 2 else "3+"] += 1
            out("   winning migration landed vs our push slot (n %d): %s | reachable (>= push+1) %d of %d" % (
                len(lags), ", ".join("%s %d" % kv for kv in b.items()), sum(1 for x in lags if x >= 1), len(lags)))
        for r in rs:                     # 12-17 Jerome: where in the slot the winning migration landed
            a = after.get((r["curve"], mode)) or {}
            if a.get("complete_slot") is not None or a.get("mig_idx") is not None:
                out("   slot pos %s: completing tx slot %s #%s of %s | migration slot %s #%s of %s | same-slot gap %s"
                    " txs | our push slot - completing slot %s | migration tx also bought the curve %s" % (
                        (r.get("mint") or "")[:8], a.get("complete_slot"), a.get("complete_idx"),
                        a.get("complete_block_txs"), a.get("mig_slot"), a.get("mig_idx"), a.get("mig_block_txs"),
                        a.get("idx_gap"), a.get("push_lag_slots"), a.get("mig_tx_curve_buy")))
        sz = [max(r["sizes"].values()) for r in rs if r.get("sizes")]  # bundle: largest single tx
        out("   tx bytes max %s | units median %s max %s | rem SOL at trigger median %s | ms signed median %s" % (
            max(sz) if sz else None, med([s["units"] for s in ok]), max([s["units"] or 0 for s in ok] or [0]),
            med([r["rem_sol"] for r in rs]), med([r.get("ms_signed") for r in rs])))
        ratio = [s["tokens"] / r["exp_tokens"] for r in rs for s in [r.get("sim") or {}]
                 if s.get("tokens") and r.get("exp_tokens") and not s.get("err") and mode == "race"]
        out("   sim SOL spent median %s | crank no-op in OK sims %d | race: sim tokens / expected median %s" % (
            med([s["sol_spent"] for s in ok]), sum(1 for s in ok if s.get("crank_noop")), med(ratio)))
        rfs = [r["race_fork"] for r in rs if isinstance(r.get("race_fork"), dict)]
        if rfs:
            def rf_class(f):
                if f.get("error"):
                    return "fork error"
                t = f.get("txs") or []
                if f.get("ok"):
                    return ("buy behind a rival (pool existed at fork slot)" if f.get("pool_existed_before")
                            else "WE MIGRATED + bought")
                if not t:
                    return "no txs"
                return "%s tx: %s" % (("crank", "buy")[min(len(t) - 1, 1)], (t[-1].get("err") or "?")[:70])
            rc = Counter(rf_class(f) for f in rfs)
            out("   RACE FORK (local mainnet copy at >= push slot: crank tx, THEN buy tx): n %d: %s" % (
                len(rfs), ", ".join("%s %d" % kv for kv in rc.most_common())))
            for lab, sel in (("we migrated", False), ("behind a rival", True)):
                g = [f for f in rfs if f.get("ok") and bool(f.get("pool_existed_before")) == sel]
                if g:
                    out("      %s: n %d | tokens / expected median %s (min_out %.2fx) | below min_out %d | crank CU %s, "
                        "buy CU %s | pool after %s SOL | fork ms %s" % (
                            lab, len(g), med([f["tok_vs_exp"] for f in g if f.get("tok_vs_exp") is not None]),
                            (g[0]["min_out"] / g[0]["exp_tokens"]) if g[0].get("min_out") and g[0].get("exp_tokens")
                            else 0, sum(1 for f in g if f.get("tokens") is not None and f.get("min_out")
                                        and f["tokens"] < f["min_out"]),
                            med([f["txs"][0].get("cu") for f in g if f.get("txs")]),
                            med([f["txs"][1].get("cu") for f in g if len(f.get("txs") or []) > 1]),
                            med([f["pool_quote"] / 1e9 for f in g if f.get("pool_quote")]),
                            med([f.get("ms") for f in g if f.get("ms")])))
            for f in [f for f in rfs if not f.get("ok")][-3:]:
                t = (f.get("txs") or [{}])[-1]
                out("      fail: %s | pool existed before %s | curve before: complete %s left %s | %s" % (
                    rf_class(f), f.get("pool_existed_before"), f.get("curve_complete_before"),
                    f.get("curve_left_before"), f.get("error") or " / ".join(t.get("logs") or [])[:260]))
        aa = [after.get((r["curve"], mode)) for r in rs if not (r.get("sim") or {}).get("err") and r.get("sim")]
        aa = [a for a in aa if a]
        nets = [a.get("net_pct") for a in aa if a.get("net_pct") is not None]
        if nets:
            out("   +hold dry net (OK sims): n %d, median %+.2f%%, mean %+.2f%%, win %.0f%%, SOL sum %+.4f" % (
                len(nets), statistics.median(nets), statistics.mean(nets), 100 * sum(1 for x in nets if x > 0) / len(nets),
                sum(a.get("net_sol") or 0 for a in aa)))
            for lab, sel in (("big first buy rode the migration slot", True), ("no big buy in that slot", False)):
                xs = [a["net_pct"] for a in aa if a.get("net_pct") is not None and bool(a.get("big_buy_rode")) == sel]
                if xs:
                    out("     %s (>= %.0f SOL): n %d, median %+.2f%%" % (lab, BIG_BUY_SOL, len(xs),
                                                                       statistics.median(xs)))
        on = [a["open_net_pct"] for a in aa if a.get("open_net_pct") is not None]
        if on:
            out("   sold into the pool's OPENING reserves (no buy behind us): n %d, median %+.2f%%, worst %+.2f%%" % (
                len(on), statistics.median(on), min(on)))
        brs = [r for r in rs if r.get("bundle") and r.get("sims")]
        sp = [r for r in brs if "sim_payer" in r]
        if sp:
            ok_sp = [r for r in sp if r.get("sim_payer")]
            out("   curve tx simmed on a funded STAND-IN payer (wallet short, sigVerify off) in %d of %d%s" % (
                len(ok_sp), len(sp), "" if len(ok_sp) == len(sp) else " (rest: %s)" % Counter(
                    r.get("sim_payer_why") for r in sp if not r.get("sim_payer")).most_common(2)))
        if mode == "complete":
            bt = {}
            for r in rs:
                if isinstance(r.get("sim"), dict) and "err" in r["sim"]:
                    k = "OK" if not r["sim"]["err"] else json.dumps(r["sim"]["err"])[:44]
                    d = bt.setdefault(r.get("trigger") or "?", Counter())
                    d[k] += 1
            if bt:
                out("   first curve sim by trigger (shred = fired on a PREDICTED state; 6002 is expected until the "
                    "buy it fired on lands, see re-sims): " + " | ".join(
                        "%s: %s" % (t, ", ".join("%s %d" % kv for kv in d.most_common())) for t, d in bt.items()))
            pc = Counter(r.get("curve") for r in rs)
            rep_c = [(k, n) for k, n in pc.most_common() if n > 1]
            out("   fires per curve: %d curves, %d fired more than once%s" % (
                len(pc), len(rep_c), (" (top %s)" % ", ".join("%s x%d" % ((k or "?")[:8], n) for k, n in rep_c[:3]))
                if rep_c else ""))
        js = [r["joint"] for r in rs if isinstance(r.get("joint"), dict)]
        if js:
            jc = Counter("noop (already migrated)" if x.get("crank_noop") else ("OK" if not x.get("err") else
                         json.dumps(x["err"])[:60]) for x in js)
            jok = [x for x in js if not x.get("err") and not x.get("crank_noop")]
            out("   COMPLETION + MIGRATION in one sim (curve buy then our MigrateV2, same state): n %d: %s" % (
                len(js), ", ".join("%s %d" % kv for kv in jc.most_common())))
            out("      OK sims: pool created %d of %d | SOL spent median %s | tokens median %s | units median %s | "
                "size max %s B" % (sum(1 for x in jok if x.get("pool_created")), len(jok),
                                   med([x["sol_spent"] for x in jok if x.get("sol_spent") is not None]),
                                   med([x["tokens"] for x in jok if x.get("tokens")]),
                                   med([x["units"] for x in jok if x.get("units")]),
                                   max([x.get("size") or 0 for x in js])))
            for x in [x for x in js if x.get("err")][-3:]:
                out("      fail: %s | %s" % (json.dumps(x["err"])[:80], " / ".join(x.get("logs") or [])[:300]))
            fks = [x["fork"] for x in js if x.get("fork")]
            if fks:
                def fk_class(f):
                    if f.get("error"):
                        return "fork error"
                    if f.get("ok") and f.get("pool_created"):
                        return "POOL CREATED"
                    t = f.get("txs") or []
                    if not t:
                        return "no txs"
                    i = len(t) - 1
                    return "%s tx: %s" % (("curve", "crank")[min(i, 1)], (t[-1].get("err") or "?")[:70])
                fc = Counter(fk_class(f) for f in fks)
                good = [f for f in fks if f.get("ok") and f.get("pool_created")]
                out("   FORK (local mainnet copy at >= push slot: curve tx, THEN crank tx): n %d: %s" % (
                    len(fks), ", ".join("%s %d" % kv for kv in fc.most_common())))
                out("      created: pool opens %s SOL / %s tokens (median) | our tokens median %s | curve tx CU %s, "
                    "crank tx CU %s | fork ms median %s" % (
                        med([f["pool_quote"] / 1e9 for f in good if f.get("pool_quote")]),
                        med([f["pool_base"] / 1e6 for f in good if f.get("pool_base")]),
                        med([f["tok"] / 1e6 for f in good if f.get("tok")]),
                        med([f["txs"][0].get("cu") for f in good if f.get("txs")]),
                        med([f["txs"][1].get("cu") for f in good if len(f.get("txs") or []) > 1]),
                        med([f.get("ms") for f in fks if f.get("ms")])))
                for f in [f for f in fks if not (f.get("ok") and f.get("pool_created"))][-3:]:
                    t = (f.get("txs") or [{}])[-1]
                    out("      fail: %s | curve after: complete %s left %s | %s" % (
                        fk_class(f), f.get("curve_complete"), f.get("curve_left"),
                        f.get("error") or " / ".join(t.get("logs") or [])[:260]))
            ccs = [x["curve_check"] for x in js if x.get("curve_check")]
            if ccs:
                post_c = Counter("no post" if not (k.get("post")) else
                                 ("complete" if k["post"]["complete"] else "NOT complete") for k in ccs)
                out("   CURVE AFTER OUR BUY (curve tx alone, curve read back): n %d: %s" % (
                    len(ccs), ", ".join("%s %d" % kv for kv in post_c.most_common())))
                for k in ccs[-6:]:
                    pre, post = k.get("pre") or {}, k.get("post") or {}
                    out("      ask %s (push left %s) | node pre: complete %s left %s | got %s | post: complete %s left %s"
                        " SOL %s | max SOL %.3f spent %s | err %s" % (
                            k.get("ask"), k.get("push_real_token"), pre.get("complete"), pre.get("real_token"),
                            k.get("got_tokens"), post.get("complete"), post.get("real_token"), post.get("real_quote"),
                            k.get("ask_max_sol") or 0, k.get("sol_spent"), json.dumps(k.get("curve_err"))[:40]))
        if brs:
            per = {}
            for r in brs:
                for x in r["sims"]:
                    d = per.setdefault(x.get("tx"), {})
                    k = "noop" if x.get("crank_noop") else ("OK" if not x.get("err") else json.dumps(x["err"])[:40])
                    d[k] = d.get(k, 0) + 1
            out("   BUNDLE first sims (each tx alone): " + " | ".join(
                "%s: %s" % (t, ", ".join("%s %d" % kv for kv in sorted(d.items(), key=lambda kv: -kv[1])))
                for t, d in per.items()))
            br = [x for x in resims if x.get("bundle") and x.get("mode") == mode]
            if br:
                later = {}
                for x in br:
                    for t in x.get("tries") or []:
                        for y in t.get("sims") or []:
                            d = later.setdefault(y.get("tx"), {})
                            k = "noop" if y.get("crank_noop") else ("OK" if not y.get("err") else
                                                                   json.dumps(y["err"])[:40])
                            d[k] = d.get(k, 0) + 1
                out("   BUNDLE re-sims (+%s s, n %d): " % ("/".join(str(w) for w in RESIM_WAITS), len(br)) + " | ".join(
                    "%s: %s" % (t, ", ".join("%s %d" % kv for kv in sorted(d.items(), key=lambda kv: -kv[1])))
                    for t, d in later.items()))
                rt = [x["buy_tokens"] / x["exp_tokens"] for x in br if x.get("buy_tokens") and x.get("exp_tokens")]
                out("   buy tx OK on a re-sim in %d of %d | tokens / expected median %s (behind the winner's buy)" % (
                    sum(1 for x in br if x.get("buy_tokens")), len(br), med(rt)))
        fb = [a.get("first_buy_after_sol") for a in after.values() if a["mode"] == mode]
        fb = [x for x in fb if x is not None]
        if fb:
            out("   first buy after the migration: median %.2f SOL, >= 10 SOL in %d of %d pools" % (
                statistics.median(fb), sum(1 for x in fb if x >= 10), len(fb)))
    resims = [r for r in resims if not r.get("bundle")]
    if resims:
        out("\n== race 6006 (curve not complete) diagnostics: %d" % len(resims))
        for r in resims[-8:]:
            f = r.get("first") or {}
            out("   %s push slot %s | node before sim: slot %s complete %s rq %s | %s" % (
                (r.get("mint") or "")[:8], r.get("push_slot"), f.get("slot"), f.get("complete"), f.get("rq"),
                " ; ".join("+%.1fs slot %s complete %s -> %s" % (
                    t["wait_s"], t.get("slot"), (t.get("curve") or {}).get("complete"),
                    "noop" if t.get("crank_noop") else json.dumps(t.get("err"))[:30] if t.get("err") else "OK")
                    for t in r.get("tries") or [])))
    if rides:
        ride_summary(rides, [r for r in trig if r.get("mode") == "ride"], out, med)
    if holds:
        hold_summary(holds, out, med)
    trades = [r for r in trig if r.get("kind") == "garm_trade"]
    if trades:
        out("\n== armed trades %d: landed %d, crank won %d, true net SOL %+.4f" % (
            len(trades), sum(1 for r in trades if r.get("landed_sig")),
            sum(1 for r in trades if (r.get("crank") or {}).get("won")), sum(r.get("true_net_sol") or 0 for r in trades)))


def mint_info(p, mint):
    """(curve dict, info dict, error) for MINT: the same info _prep builds (acc, st, fee recipient incl. mayhem)."""
    curve = curve_of(mint)
    raw = p.account(curve, "confirmed")
    c = gc.parse_curve(raw) if raw else None
    if not c:
        return None, None, "bonding curve unreadable for this mint"
    mi = (p.rpc("getAccountInfo", [mint, {"encoding": "base64", "commitment": "confirmed"}]) or {}).get("value") or {}
    prog = mi.get("owner")
    if prog not in (gc.TOKEN, gc.TOKEN_2022):
        return c, None, "mint account unreadable / not a token mint"
    info = {"curve": curve, "mint": mint, "prog": prog, "creator": c.get("creator"),
            "quote_mint": c.get("quote_mint", gc.WSOL), "mayhem": c.get("is_mayhem"), "cashback": c.get("is_cashback")}
    info["acc"] = gc.derive(mint, p.b.me, p.pump_g["withdraw_authority"], base_prog=prog)
    glob = p.refresh_global()
    info["fee_recipient"] = p.pump_g["fee_recipient"]
    if info.get("mayhem"):
        if p.amm_reserved:
            glob = dict(glob, protocol_recipients=list(p.amm_reserved))
        if p.pump_g.get("reserved_recipients"):
            info["fee_recipient"] = cp._pick(p.pump_g["reserved_recipients"], curve)
    info["st"] = gp.state_for(gc.event_for(info["acc"]), glob, info["creator"], prog, p.seed_sol_lam, p.seed_tok_raw)
    return c, info, None


def overbuy_cli(mint, x=1.2, log=print):  # pragma: no cover - box I/O
    """12-20 Jerome ('will they revert if we overcorrect?'): simulate (never send) our ride buy_v2 on MINT's open
    curve asking x times the tokens left, as a funded stand-in payer (sigVerify off, unsigned):
      A  amount = left x X, max_sol_cost = cost of what is LEFT (+fee +slip): passes only if pump checks
         max_sol_cost against what it actually FILLS (partial_fill),
      B  amount = left x X, max_sol_cost = cost of the whole ask (what GRAD_RIDE_HEADROOM_PCT sends),
      C  amount = left, max_sol_cost = cost of left (today's ask, the control).
    Each line: error, tokens we got vs left, SOL spent, curve complete after. Pick a curve near completion
    (card / grad-watched.txt) so the stand-in can pay for it."""
    p = Arm.from_env_arm(fire=False, out=os.path.join(HERE, "grad-overbuy.jsonl"), log=log)
    c, info, err = mint_info(p, mint)
    if err:
        print(json.dumps({"ok": False, "error": err}))
        return 2
    if c.get("complete") or c["real_token"] <= 0:
        print(json.dumps({"ok": False, "error": "curve already complete: pick an open curve"}))
        return 2
    import copy
    rt = c["real_token"]
    slip = p.complete_slip_bps
    left_cost = gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] * (10_000 + slip) // 10_000
    amt_x, cost_x, _ = ride_ask(c, (x - 1) * 100, slip)
    sp = p.sim_payer(cost_x + 200_000_000, exclude={info["fee_recipient"], p._buyback(info)})
    if not sp:
        print(json.dumps({"ok": False, "error": "no funded stand-in (set GRAD_SIM_PAYER)"}))
        return 2
    addr, lam0 = sp
    b = copy.copy(p.b)
    b.me, b.nonce_pub = addr, None
    uva = cp.pda([b"user_volume_accumulator", cp.key(addr)], gc.PUMP)
    init_uva = p.account(uva, "processed") is None
    bh = p.recent_bh or (p.rpc("getLatestBlockhash", [{"commitment": "confirmed"}]) or {}).get("value", {}).get("blockhash")
    tok_ata = cp.ata(addr, info["prog"], mint)
    log("[overbuy] %s curve left %d raw tokens (%.4f SOL incl fee) | stand-in %s (%.1f SOL) | x %.2f | SIM ONLY" % (
        mint, rt, left_cost / 1e9, addr, lam0 / 1e9, x))
    out = {"mint": mint, "left": rt, "x": x}
    for name, ask in (("A over-ask, cap = cost of left", (amt_x, left_cost)),
                      ("B over-ask, cap = cost of ask", (amt_x, cost_x)),
                      ("C ask = left (control)", (rt, left_cost))):
        txs, _ = p.build_bundle("ride", c, info, None, builder=b, init_uva=init_uva, ask=ask)
        raw = gc.unsigned_tx(addr, txs[0], bh, [p.alt] if p.alt else [])
        sim = p.rpc("simulateTransaction", [raw, {
            "encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True, "commitment": "processed",
            "accounts": {"encoding": "base64", "addresses": [addr, tok_ata, info["curve"]]}}]) or {}
        val = sim.get("value") or {}
        sv = sim_view(val, lam0)
        accs = val.get("accounts") or []
        post = gc.parse_curve(base64.b64decode(accs[2]["data"][0])) if len(accs) > 2 and accs[2] else None
        row = {"ask_tokens": ask[0], "max_sol": round(ask[1] / 1e9, 6), "err": sv["err"], "tokens": sv["tokens"],
               "sol_spent": sv["sol_spent"], "complete_after": post.get("complete") if post else None,
               "left_after": post.get("real_token") if post else None, "logs": sv["logs"]}
        out[name[0]] = row
        log("[overbuy] %s: ask %d max %.4f SOL -> err %s | got %s of %d left | spent %s SOL | complete after %s (left %s)" % (
            name, ask[0], ask[1] / 1e9, sv["err"], sv["tokens"], rt, sv["sol_spent"], row["complete_after"],
            row["left_after"]))
        if sv["err"]:
            log("           logs: %s" % " | ".join(sv["logs"][-3:]))
    p.write(dict(out, kind="garm_overbuy", t=time.time()))
    print(json.dumps(out, default=str))
    return 0


def sellbag_cli(mint, apply=False, log=print):  # pragma: no cover - box I/O
    """12-18 Jerome (H7Y2KbTN bag left unsold): sell the sniper wallet's WHOLE balance of MINT now through the ride
    sell path (pool sell if the curve is complete, else pump sell_v2 back on the curve; min_out 1 = any price;
    fan-out staked + Sender (+ Jito on the pool sell), resent until it lands or GRAD_RIDE_SELL_MAX_S).
    Dry unless --apply AND CONFIRM=1. Last stdout line is JSON {ok, sig, sol_out, where, ...}. Safe beside a
    running grad_arm (own process, same wallet; reads the balance fresh)."""
    def done(**kw):
        print(json.dumps(kw, default=str), flush=True)
        return 0 if kw.get("ok") else 2
    fire = bool(apply) and os.environ.get("CONFIRM") == "1"
    p = Arm.from_env_arm(fire=fire, out=os.path.join(HERE, "grad-sellbag.jsonl"), log=log)
    c, info, err = mint_info(p, mint)
    if err:
        return done(ok=False, error=err, mint=mint)
    curve, prog = info["curve"], info["prog"]
    tok_acct = cp.ata(p.b.me, prog, mint)
    qty = p._token_balance(tok_acct)
    pool_live = p.account(info["acc"]["pool"], "confirmed") is not None
    on_curve = not c.get("complete")
    where = "curve" if on_curve else "pool"
    log("[sellbag] %s wallet %s tokens %s | curve complete %s | pool exists %s | sell on %s | %s" % (
        mint, p.b.me, qty, c.get("complete"), pool_live, where, "LIVE" if fire else "DRY (needs --apply + CONFIRM=1)"))
    if not qty:
        return done(ok=False, error="no balance of this mint in the sniper wallet", mint=mint, where=where)
    if not on_curve and not pool_live:
        return done(ok=False, error="curve complete but pool not created yet (not migrated): nothing to sell into",
                    mint=mint, tokens=qty)
    quote = None
    try:        # 12-23: what a full sell returns now, before fees of the tx itself
        if on_curve:
            vt, vq_ = int(c["virtual_token"]), int(c["virtual_quote"])
            gross = vq_ * qty // (vt + qty)
            quote = gross * (10000 - CURVE_FEE_BPS) // 10000
        elif "st" in info:
            st = p._ride_tp_read(info)
            quote = tp_value(qty, st["base"], st["quote"], st["vq"], info["st"]["fee_bps"], None)[0]
    except Exception as e:  # noqa: BLE001
        log("[sellbag] quote unavailable: %r" % (e,))
    exp_sol = round(quote / 1e9, 6) if quote is not None else None
    log("[sellbag] expected SOL out now (pool / curve fee included, tx fee not): %s" % exp_sol)
    if not fire:
        return done(ok=True, dry=True, mint=mint, tokens=qty, where=where, expected_sol=exp_sol)
    bal0 = p.balance()
    sell = p._ride_sell(info, tok_acct, self_crank=False, on_curve=on_curve)
    p.sleep(1.0)
    left = p._token_balance(tok_acct)
    out = (p.balance() - bal0) / 1e9
    rec = {"kind": "garm_sellbag", "mint": mint, "where": where, "tokens": qty, "sell": sell, "left": left,
           "sol_out": out, "t": time.time()}
    try:
        p.write(rec)
    except Exception:  # noqa: BLE001
        pass
    return done(ok=bool(sell.get("sell_sig")) and not left, sig=sell.get("sell_sig"), sol_out=round(out, 6),
                where=where, tokens=qty, left=left, tries=len(sell.get("tries") or []), sold_by=sell.get("sold_by"))


def rts_cli(mint, log=print):  # pragma: no cover - box I/O
    """12-19: page a curve's whole history with the live tracker (same threads / chunks / page size as the sniper,
    GRAD_RTS_* env), print progress, time, credits and rts. Checkpoints in GRAD_RTS_DIR like the sniper's."""
    k = os.environ.get("HELIUS_MAIN_KEY")
    if not k:
        log("HELIUS_MAIN_KEY missing (source ~/.shredenv first)")
        return 1
    curve = curve_of(mint)
    t = grts.Tracker(cp.Http(timeout=90.0).post, "https://mainnet.helius-rpc.com/?api-key=" + k, lambda c: mint,
                     log=log, threads=_env("GRAD_RTS_THREADS", grts.THREADS, int),
                     chunks=_env("GRAD_RTS_CHUNKS", grts.CHUNKS, int), limit=_env("GRAD_RTS_LIMIT", grts.LIMIT, int),
                     path=os.environ.get("GRAD_RTS_DIR", grts.DIR),
                     max_credits=_env("GRAD_RTS_MAX_CREDITS", 0, int), day_credits=0)
    stop = threading.Event()
    for i in range(t.threads):
        threading.Thread(target=t.worker, args=(stop,), daemon=True).start()
    t0 = time.time()
    t.watch(curve, 0.0)
    while True:
        time.sleep(2.0)
        v = t.value(curve)
        log("%5.0f s | %s chunks %s pages %d trades %d wallets %d both %d | credits %d" % (
            time.time() - t0, v.get("rts_state"), v.get("rts_chunks"), v.get("rts_pages") or 0,
            v.get("rts_trades") or 0, v.get("rts_wallets") or 0, v.get("rts_both") or 0, t.credits))
        if v.get("rts_state") in ("ready", "error", "capped", "budget"):
            break
    stop.set()
    log(json.dumps(dict(v, mint=mint, curve=curve, secs=round(time.time() - t0, 1), credits=t.credits)))
    return 0 if v.get("rts_state") == "ready" else 2


def _err_code(err):
    if not err:
        return None
    try:
        ie = err.get("InstructionError") if isinstance(err, dict) else None
        if ie and isinstance(ie[1], dict) and "Custom" in ie[1]:
            return ie[1]["Custom"]
    except Exception:  # noqa: BLE001
        pass
    return str(err)[:40]


def sendsplit_cli(path, hours=24.0, chain=False, out=print):
    """12-22 (coordinator, before the leader send: how much of the misses is trigger, send or in-slot?): per ride fire
    since --hours, from the rows only (no RPC unless --chain):
      cross  = the newest forwarded shred buy on that curve before we fired (garm_shred_seen; the buy that took the
               curve under the cap, as shreds saw it: slot, ms into the slot)
      trig   = ms from that shred to our fire (WS push wait + queue), and push slot - shred slot
      land   = our landing slot - push slot, and - shred slot
      --chain: the completer's slot (first successful curve tx in slots >= min(shred, push) slot that isn't
               ours, getSignaturesForAddress on the curve, 1 call per miss) -> each 6005 is classed against OUR
               push and landing slots (12-22 fix: the first split assumed the WS push comes after the crossing slot
               executed; split0 showed it arrives INSIDE that slot (land - push 0 on wins), so 'completer in the
               crossing slot' was not a trigger loss):
               EARLY   (completer before our push slot: gone before our state showed it),
               SEND    (completer in our push slot or later, but before the slot we landed in: a faster send could
                        have put us in its slot),
               IN-SLOT (completer in our landing slot, ahead of us: fee / order / route).
      A shred row that reached us AFTER the fire (trig_ms < 0) is not what triggered us: counted apart."""
    import statistics as st
    rows = [json.loads(x) for x in open(path) if x.strip()]
    t_min = time.time() - hours * 3600
    seen = {}
    for r in rows:
        if r.get("kind") == "garm_shred_seen" and r.get("bkind") != "touch":
            seen.setdefault(r.get("curve"), []).append(r)
    tr = [r for r in rows if r.get("kind") == "garm_trade" and r.get("ride") and not r.get("crew")
          and (r.get("t") or 0) >= t_min]
    out("SEND SPLIT: %d ride fires in the last %.0f h (%s)" % (len(tr), hours, path))
    out("%-9s %-5s %-7s %10s %7s %9s %8s %8s %6s %s" % ("mint", "trig", "outcome", "cross slot", "ms_in", "trig_ms",
                                                        "push-x", "land-p", "land-x", "class / tpu"))
    agg = {}
    detail = []
    rpc_url = os.environ.get("RPC")
    for r in tr:
        oc = "BAG" if r.get("tokens") else ("err %s" % _err_code(r.get("landed_err")) if r.get("landed_slot")
                                           else "no land")
        oc = oc.replace("err 6005", "6005").replace("err 6002", "6002")
        cands = [x for x in seen.get(r.get("curve"), []) if (x.get("t") or 0) <= (r.get("t") or 0) + 0.05
                 and (r.get("t") or 0) - (x.get("t") or 0) < 30]
        cx = cands[-1] if cands else None
        xs = cx.get("slot") if cx else None
        trig_ms = round(1000 * (r["t"] - cx["t"])) if cx else None
        push = r.get("slot") if (r.get("trigger") or "ws") == "ws" else None
        land = r.get("landed_slot")
        tpu = next((x for x in (r.get("send_results") or []) if x.get("route") == "tpu"), None)
        # 12-22: the EARLIEST shred row in the push slot (the matched row is the newest, often a later buy that
        # reached us after the fire): positive = shreds had that slot's first buy before the WS push
        first = [x for x in cands if push and x.get("slot") == push]
        first_ms = round(1000 * (r["t"] - first[0]["t"])) if first else None
        cls = "first shred %s ms before fire; " % first_ms if first_ms is not None else ""
        if chain and rpc_url and oc == "6005" and land and (xs or push):
            try:
                comp = _ss_completer(rpc_url, r, xs, push, land)
                cls = sendsplit_class(comp.get("slot"), push, land) + (" (completer slot %s)" % comp.get("slot"))
                agg.setdefault("_cls", {}).setdefault(cls.split()[0], 0)
                agg["_cls"][cls.split()[0]] += 1
                detail.append(_ss_row(r, comp, push, land))
            except Exception as e:  # noqa: BLE001
                cls = "chain err %r" % (e,)
        if tpu:
            cls += " tpu ready %s/%s" % (sum(1 for x in tpu.get("leaders") or [] if x[3]), len(tpu.get("leaders") or []))
        out("%-9s %-5s %-7s %10s %7s %9s %8s %8s %6s %s" % (
            (r.get("mint") or "")[:8], (r.get("trigger") or "ws")[:5], oc, xs, cx.get("ms") if cx else None, trig_ms,
            (push - xs) if push and xs else None, (land - push) if land and push else None,
            (land - xs) if land and xs else None, cls))
        a = agg.setdefault(oc, {"trig": [], "lp": [], "lx": [], "px": []})
        for k, v in (("trig", trig_ms), ("lp", (land - push) if land and push else None),
                     ("lx", (land - xs) if land and xs else None), ("px", (push - xs) if push and xs else None)):
            if v is not None:
                a[k].append(v)
    out("")
    cl = agg.pop("_cls", {})
    out("by outcome: median trig_ms | push - cross slots | land - push slots | land - cross slots")
    for k, a in sorted(agg.items()):
        med = lambda v: st.median(v) if v else None  # noqa: E731
        out("  %-8s n %-3d trig %s ms | push-x %s | land-p %s | land-x %s" % (
            k, max(len(v) for v in a.values()), med(a["trig"]), med(a["px"]), med(a["lp"]), med(a["lx"])))
    late = sum(1 for v in agg.values() for x in v["trig"] if x < 0)
    out("shred rows that reached us after the fire (trig_ms < 0, so the shred feed was slower than the WS push): %d"
        % late)
    if cl:
        out("6005 classes: " + ", ".join("%s %d" % kv for kv in sorted(cl.items())))
    if detail:
        out("")
        out("6005 detail (completer = the LAST successful tx before ours that paid SOL INTO the curve account;"
            " after it the curve is complete, so only migrations / failed buys follow):")
        hdr = ("mint", "class", "payer", "comp slot", "slots", "comp idx", "our idx", "ahead", "comp SOL",
               "WS rem", "buys", "comp fee", "comp tip", "our fee", "our tip", "via")
        fmt = "%-9s %-7s %-9s %10s %5s %8s %7s %6s %8s %7s %4s %9s %9s %8s %8s %s"
        out(fmt % hdr)
        for d in detail:
            out(fmt % tuple(d))
        out("slots = our landing slot - completer slot; ahead = block positions ahead of us in the same slot;"
            " comp SOL = SOL the completer put into the curve; WS rem = SOL left in the WS push we fired on;"
            " buys = successful curve buys from the push slot up to and including the completer (1 = the"
            " completer was the first buy after our push state); fees in lamports (base + priority), tips"
            " = Jito / Sender tip accounts; via = top-level program of the completer (pump = direct, else a router)")
    out("Classes are against our push and landing slots: SEND = completer landed before the slot we landed in "
        "(a faster send could have put us in its slot), IN-SLOT = same slot, ahead of us (fee / order).")
    return 0


_SS_JITO = {"96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
            "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY", "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
            "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh", "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
            "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL", "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT"}


def _ss_sigs_back(url, addr, lo, pages=20):
    """12-22: the curve's signatures paged back (getSignaturesForAddress, `before`) until one is older than slot
    `lo` (the first split read only the newest 100, which on busy / spammed curves never reached the fire: 4 of 8
    6005s came back 'completer slot None')."""
    out, before = [], None
    for _ in range(pages):
        opt = {"limit": 1000}
        if before:
            opt["before"] = before
        got = cp_rpc(url, "getSignaturesForAddress", [addr, opt]) or []
        out += got
        if not got or got[-1]["slot"] < lo or len(got) < 1000:
            break
        before = got[-1]["signature"]
    return out


def _ss_tx(url, sig, curve=None):
    """One tx: payer, CU price, fee (meta.fee, base + priority), tips (Jito + Sender tip accounts), SOL into
    `curve` (lamport change of the curve account: > 0 = a buy landed SOL there, < 0 = sell / migration),
    top-level programs."""
    tx = cp_rpc(url, "getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                              "commitment": "confirmed"}]) or {}
    msg = (tx.get("transaction") or {}).get("message") or {}
    meta = tx.get("meta") or {}
    keys = list(msg.get("accountKeys") or [])
    la = meta.get("loadedAddresses") or {}
    keys += list(la.get("writable") or []) + list(la.get("readonly") or [])
    price = None
    progs = []
    for ix in msg.get("instructions") or []:
        try:
            pk = keys[ix["programIdIndex"]]
        except Exception:  # noqa: BLE001
            continue
        if pk != "ComputeBudget111111111111111111111111111111":
            progs.append(pk)
            continue
        try:
            d = _b58dec(ix.get("data") or "")
        except Exception:  # noqa: BLE001
            continue
        if d[:1] == b"\x03" and len(d) >= 9:
            price = int.from_bytes(d[1:9], "little")
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    tip = 0
    into = 0
    for i, k in enumerate(keys[:len(post)]):
        if i >= len(pre):
            continue
        if post[i] > pre[i] and (k in _SS_JITO or k in _ss_sender_tips()):
            tip += post[i] - pre[i]
        if curve and k == curve:
            into = post[i] - pre[i]
    if curve:  # SOL quote held as WSOL in a token account the curve owns (buy_v2 curves) counts too
        wsol = "So11111111111111111111111111111111111111112"

        def _w(bals):
            return {b.get("accountIndex"): int((b.get("uiTokenAmount") or {}).get("amount") or 0)
                    for b in bals or [] if b.get("owner") == curve and b.get("mint") == wsol}
        wpre, wpost = _w(meta.get("preTokenBalances")), _w(meta.get("postTokenBalances"))
        into += sum(wpost.get(k, 0) - wpre.get(k, 0) for k in set(wpre) | set(wpost))
    logs = " ".join(meta.get("logMessages") or [])
    kind = "MIGRATE+buy" if "Migrate" in logs and "Buy" in logs else (
        "MIGRATE" if "Migrate" in logs else "buy" if "Buy" in logs else "sell" if "Sell" in logs else "other")
    via = next((p for p in progs if p not in ("11111111111111111111111111111111",
                                               "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                                               "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efjaKDkxdpf8nE",
                                               "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")), None)
    return {"payer": keys[0] if keys else "", "price": price, "tip": tip, "kind": kind, "fee": meta.get("fee"),
            "into": into, "via": via, "ok": meta.get("err") is None and bool(tx)}


def _ss_block_sigs(url, slot, cache):
    if slot not in cache:
        b = cp_rpc(url, "getBlock", [slot, {"encoding": "json", "transactionDetails": "signatures",
                                            "rewards": False, "maxSupportedTransactionVersion": 1,
                                            "commitment": "confirmed"}]) or {}
        cache[slot] = b.get("signatures") or []
    return cache[slot]


def _ss_completer(url, r, xs, push, land, max_tx=150):
    """12-22: the tx that completed the curve before our 6005 buy = the LAST successful tx before ours (slot, then
    block index) whose curve-account lamport change is > 0 (SOL paid in: any buy, direct, inner-instruction or
    router). Once the curve is complete only migrations (SOL out) and failed buys follow, so later txs are
    skipped by construction (the first split took the first tx of any kind after the crossing slot, which was
    often the migration or a spam tx that only lists the curve). Walks back from our landing slot, newest first,
    one getBlock per slot for the order; counts the buys from the push slot to the completer."""
    curve, ours = r["curve"], r.get("landed_sig")
    lo = min(v for v in (xs, push) if v) - 3
    sigs = [x for x in _ss_sigs_back(url, curve, lo) if not x.get("err") and x.get("signature") != ours
            and lo <= x["slot"] <= land]
    blocks = {}
    by_slot = {}
    for x in sigs:
        by_slot.setdefault(x["slot"], []).append(x["signature"])
    ours_idx = None
    if ours:
        bl = _ss_block_sigs(url, land, blocks)
        ours_idx = bl.index(ours) if ours in bl else None
    seen_buys = []
    n = 0
    comp = {}
    for slot in sorted(by_slot, reverse=True):
        bl = _ss_block_sigs(url, slot, blocks)
        cand = [(bl.index(sg) if sg in bl else -1, sg) for sg in by_slot[slot]]
        if slot == land and ours_idx is not None:
            cand = [c for c in cand if c[0] < ours_idx]
        for idx, sg in sorted(cand, reverse=True):
            if n >= max_tx:
                break
            n += 1
            t = _ss_tx(url, sg, curve)
            if t["ok"] and t["into"] > 0:
                if not comp:
                    comp = dict(t, slot=slot, idx=idx, sig=sg)
                if push is None or slot >= push:
                    seen_buys.append(sg)
                elif comp:
                    break
        if comp and push is not None and slot < push:
            break
    o = _ss_tx(url, ours, curve) if ours else {}
    comp["ours"] = o
    comp["ours_idx"] = ours_idx
    comp["buys"] = len(seen_buys) if comp.get("sig") else 0
    comp["scanned"] = n
    return comp


def _ss_row(r, c, push, land):
    o = c.get("ours") or {}
    same = c.get("slot") == land
    return [(r.get("mint") or "")[:8], sendsplit_class(c.get("slot"), push, land), (c.get("payer") or "?")[:8],
            c.get("slot"), (land - c["slot"]) if c.get("slot") else None,
            c.get("idx") if same else None, c.get("ours_idx"),
            (c["ours_idx"] - c["idx"]) if same and c.get("ours_idx") is not None and c.get("idx", -1) >= 0 else None,
            round(c["into"] / 1e9, 3) if c.get("into") else None, r.get("rem_sol"), c.get("buys"),
            c.get("fee"), c.get("tip"), o.get("fee"), o.get("tip"),
            "pump" if (c.get("via") or "").startswith("6EF8") else (c.get("via") or "?")[:8]]


def _ss_sender_tips():
    try:
        return set(cp.SENDER_TIPS)
    except Exception:  # noqa: BLE001
        return set()


def _b58dec(s):
    a = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = 0
    for ch in s:
        n = n * 58 + a.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + raw


def sendsplit_class(comp, push, land):
    """12-22: class one 6005 by the completer's slot vs our WS push slot and landing slot."""
    if comp is None or land is None:
        return "?"
    if push is not None and comp < push:
        return "EARLY"
    if comp < land:
        return "SEND"
    if comp == land:
        return "IN-SLOT"
    return "?"


def cp_rpc(url, method, params):
    import urllib.request
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                  "params": params}).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as f:
        return json.loads(f.read()).get("result")


def pollcheck_cli(path, out=print):
    """12-19 Jerome ('as long as it polls every 0.15 seconds and that holds then we're good'): per armed ride hold,
    the real time between pool reads (p50 / p95 / max), RPC call ms, read slot behind the newest shred slot, and the
    study class (no_big = no >= 5 SOL buy in the migration slot) with rivals' failed curve txs."""
    rows = [json.loads(x) for x in open(path) if x.strip()]
    after = {r.get("curve"): r for r in rows if r.get("kind") == "garm_ride_after"}
    tr = [r for r in rows if r.get("kind") == "garm_trade" and isinstance(r.get("tp"), dict)
          and isinstance(r["tp"].get("gap_s"), dict)]
    out("POLL CHECK: %d ride holds with read timing (target = poll column, seconds)" % len(tr))
    out("%-9s %5s %5s %7s %7s %7s %7s %7s %9s %13s %6s %7s %7s" % (
        "mint", "poll", "reads", "gap p50", "gap p95", "gap max", "rpc p50", "rpc max", "lag p50/mx", "exit",
        "class", "rival_f", "net %"))
    p95s = []
    for r in tr:
        tp = r["tp"]
        g, m, lg = tp["gap_s"], tp.get("rpc_ms") or {}, tp.get("lag_slots") or {}
        p95s.append(g["p95"])
        af = after.get(r.get("curve")) or {}
        net = (100.0 * r["true_net_sol"] / tp["cost_sol"]) if r.get("true_net_sol") is not None and tp.get("cost_sol") \
            else None
        out("%-9s %5s %5s %7.3f %7.3f %7.3f %7s %7s %9s %13s %6s %7s %7s" % (
            (r.get("mint") or "")[:8], tp.get("poll_s"), tp.get("reads"), g["p50"], g["p95"], g["max"],
            m.get("p50", "-"), m.get("max", "-"), "%s/%s" % (lg.get("p50", "-"), lg.get("max", "-")), r.get("exit"),
            af.get("study_class", "?"), af.get("rival_fails", "-"), "-" if net is None else "%+.1f" % net))
    if p95s:
        out("  holds with read-gap p95 > 0.25 s: %d of %d" % (sum(1 for x in p95s if x > 0.25), len(p95s)))


def sendping_cli(n=10):
    """Warm round trip (ms) from this box to every Helius Sender region (GET /ping) and the staked RPC
    (getHealth): pick the lowest for GRAD_SENDER_URL. No key is sent to Sender (plain HTTP)."""
    import statistics as st
    rows = [(r, Lane("sender", "http://%s.helius-rpc.com/fast?swqos_only=true" % h, 0)) for r, h in SENDER_REGIONS.items()]
    k = os.environ.get("HELIUS_MAIN_KEY") or os.environ.get("HELIUS_API_KEY")
    if k:
        rows.append(("staked", Lane("staked", "https://mainnet.helius-rpc.com/?api-key=" + k, 0)))
    time.sleep(1.5)                       # each lane warms once on start (TLS / TCP setup)
    print("route      median   min    max   (ms, %d warm pings each)" % n)
    for r, ln in rows:
        ms = []
        for _ in range(n):
            ln.warm()
            if ln.last_warm_ms is not None:
                ms.append(ln.last_warm_ms)
            time.sleep(0.1)
        cur = (sender_url_from_env() or "").split("//")[-1].split(".")[0]
        mark = "  <- GRAD_SENDER_URL now" if r != "staked" and cur == SENDER_REGIONS[r] else ""
        print("%-8s %7s %6s %6s%s" % (r, round(st.median(ms), 1) if ms else "ERR", min(ms) if ms else "-",
                                       max(ms) if ms else "-", mark))
    return 0


def senderprobe_cli(send=False, url=None):  # pragma: no cover - box I/O
    """12-23: post through the LIVE Sender lane (same Lane class, URL from GRAD_SENDER_URL / default, or --url
    fra|beta|full). Always: one sendTransaction of a junk tx -> HTTP status + raw body (a JSON error = the
    endpoint speaks JSON-RPC). --send + CONFIRM=1: a real self-transfer of 1 lamport + the 5,000-lamport Sender
    tip + CU price from the sniper wallet (~0.00001 SOL), then its landing slot. The key never prints."""
    from solders.compute_budget import set_compute_unit_limit, set_compute_unit_price
    from solders.hash import Hash
    from solders.pubkey import Pubkey
    from solders.system_program import TransferParams, transfer
    from solders.transaction import Transaction
    if url:
        os.environ["GRAD_SENDER_URL"] = url
    su = sender_url_from_env()
    shown = (su or "").split("api-key=")[0] + ("api-key=<env>" if "api-key=" in (su or "") else "")
    print("sender url: %s" % shown)
    ln = Lane("sender", su, 0)
    time.sleep(1.0)
    res = []
    ln.send(base64.b64encode(b"\x00" * 64).decode(), res.append)
    t0 = time.time()
    while not res and time.time() - t0 < 6:
        time.sleep(0.05)
    print("junk tx -> %s" % json.dumps(res[0] if res else "no reply"))
    if not send:
        return 0
    if os.environ.get("CONFIRM") != "1":
        print("live send needs CONFIRM=1")
        return 1
    k = os.environ.get("HELIUS_MAIN_KEY") or os.environ.get("HELIUS_API_KEY")
    rpc_url = "https://mainnet.helius-rpc.com/?api-key=" + k
    kp = gp.load_keypair(_env("GRAD_KEY", "/root/grad_key.json"))
    http = cp.Http()

    def call(m, params):
        r = http.post(rpc_url, {"jsonrpc": "2.0", "id": 1, "method": m, "params": params})
        return r.get("result")
    bh = Hash.from_string(call("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"])
    ixs = [set_compute_unit_limit(1400), set_compute_unit_price(2_000_000),
           transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=kp.pubkey(), lamports=1)),
           transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=Pubkey.from_string(cp.SENDER_TIPS[0]),
                                   lamports=RIDE_SENDER_TIP))]
    tx = Transaction.new_signed_with_payer(ixs, kp.pubkey(), [kp], bh)
    sig = str(tx.signatures[0])
    res = []
    t0 = time.time()
    ln.send(base64.b64encode(bytes(tx)).decode(), res.append)
    while not res and time.time() - t0 < 6:
        time.sleep(0.02)
    print("real tx %s -> %s" % (sig[:16], json.dumps(res[0] if res else "no reply")))
    while time.time() - t0 < 15:
        st = (call("getSignatureStatuses", [[sig]]) or {}).get("value") or [None]
        if st[0]:
            print("LANDED slot %s err %s after %.2f s (sent only via Sender)" % (
                st[0].get("slot"), st[0].get("err"), time.time() - t0))
            return 0
        time.sleep(0.1)
    print("NOT LANDED in 15 s (Sender did not forward it)")
    return 2


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    if not a:
        print(__doc__)
        return 0

    def opt(name, default):
        return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else default
    if a[0] == "run":
        run("--fire" in a, opt("--out", os.path.join(HERE, "grad-arm.jsonl")), log=lambda s: print(s, flush=True))
        return 0
    if a[0] == "slotpos":         # 12-17: slot position for rows logged before garm_after carried it
        path = a[1] if len(a) > 1 and not a[1].startswith("--") else os.path.join(HERE, "grad-arm.jsonl")
        slotpos_cli(path, int(opt("--n", "5")))
        return 0
    if a[0] == "gtcheck":         # 12-17: hold-after numbers vs GeckoTerminal minute candles
        gtcheck_cli(a[1] if len(a) > 1 else os.path.join(HERE, "grad-arm.jsonl"))
        return 0
    if a[0] == "holdafter":       # 12-17: hold-after stats for ride trades sold before the live hook
        path = a[1] if len(a) > 1 and not a[1].startswith("--") else os.path.join(HERE, "grad-arm.jsonl")
        holdafter_cli(path, write="--no-write" not in a)
        return 0
    if a[0] == "sellbag":         # 12-18: sell a stuck bag now (dry unless --apply + CONFIRM=1)
        if len(a) < 2:
            print("usage: grad_arm.py sellbag MINT [--apply]")
            return 1
        return sellbag_cli(a[1], apply="--apply" in a)
    if a[0] == "overbuy":         # 12-20: sim only: does an over-ask fill just the remainder (partial_fill)?
        if len(a) < 2:
            print("usage: grad_arm.py overbuy MINT [--x 1.2]")
            return 1
        return overbuy_cli(a[1], float(opt("--x", "1.2")))
    if a[0] == "rts":             # 12-19: page one curve's history now (speed / credits check), print rts
        if len(a) < 2:
            print("usage: grad_arm.py rts MINT")
            return 1
        return rts_cli(a[1])
    if a[0] == "pollcheck":       # 12-19: real hold read interval + lag vs shreds + study class per trade
        pollcheck_cli(a[1] if len(a) > 1 and not a[1].startswith("--") else os.path.join(HERE, "grad-arm.jsonl"))
        return 0
    if a[0] == "sendsplit":       # 12-22: misses split into trigger delay / send-to-land / in-slot
        sendsplit_cli(a[1] if len(a) > 1 and not a[1].startswith("--") else os.path.join(HERE, "grad-ride.jsonl"),
                      float(opt("--hours", "24")), chain="--chain" in a)
        return 0
    if a[0] == "senderprobe":     # 12-23: does the live Sender lane get a JSON reply / land a real tx?
        return senderprobe_cli(send="--send" in a, url=opt("--url", None))
    if a[0] == "sendping":        # 12-21: round trip to each Sender region + staked RPC from this box
        return sendping_cli(int(opt("--n", "10")))
    if a[0] == "summary":
        path = a[1] if len(a) > 1 and not a[1].startswith("--") else os.path.join(HERE, "grad-arm.jsonl")
        summarize(path)
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
