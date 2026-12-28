"""MZFq funding-settlement drift trader ("BOTH"). DRY RUN unless armed. REAL MONEY when armed.

Rule (research/flushfade fundxv / fundlive, 12-09): for a perp whose predicted funding |f| >= DRIFT_THR % with the
settlement T DRIFT_LEAD_S seconds away, take the side that RECEIVES funding (f > 0: short, f < 0: long), hold through
T to collect it, flip to the opposite side at T + DRIFT_FLIP_S (one order of 2x size, one-way mode) and close at
T + DRIFT_EXIT_S. Venues: Bybit, OKX, Gate, MEXC, Bitget, Hyperliquid (no Binance).

Sizing: notional = min(DRIFT_SIZE_X x venue equity (compounds), the depth cap, DRIFT_MAX_NOTIONAL (default
$1,000: Jerome 12-09, run only at the size that keeps the full edge). The depth cap is
the largest notional whose book walk (VWAP vs mid) stays <= DRIFT_SLIP_CAP % for the entry (1x) AND for the flip (2x,
other side), read from the live book when the trade is taken. Skipped below DRIFT_MIN_NOTIONAL, or when the margin
(notional / DRIFT_LEV) doesn't fit in the venue's free equity ('margin full').

Tails: every leg has a hard stop at DRIFT_STOP_PCT % adverse price move from its entry (3x isolated is liquidated near
33% - maintenance margin, so the default 8% = -24% of margin, well before it). Dry run checks the stop on the book
mid every DRIFT_STOP_POLL_S; live puts the stop on the exchange (Bybit: position trading-stop on mark price) AND
watches it. New trades halt for the UTC day once the day's realised P&L < -DRIFT_DAY_LOSS_PCT % of start-of-day
equity, and at once after `stop` (kill switch file DIR/KILL; `flatten` also closes everything open).

Modes: without DRIFT_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK everything is paper: real public books, VWAP fills, venue
taker fees, the predicted funding at T, paper equity DRIFT_START_EQ per venue. With it, venues that have a live
executor AND keys in env trade real orders; the others are skipped (never silently paper-traded in live mode).
Live executors so far: Bybit (BYBIT_DRIFT_KEY / BYBIT_DRIFT_SECRET; use a SUBACCOUNT so equity and margin are not the
shortbook's) and Bitget (BITGET_DRIFT_KEY / _SECRET / _PASSPHRASE; 12-09, `bitget-probe` checks order permission
with one unfillable post-only order first). The rest are added and checked one venue at a time (`check` first). Key env names: MEXC_DRIFT_KEY /
MEXC_DRIFT_SECRET (read-only check so far), later OKX_DRIFT_KEY/_SECRET/_PASSPHRASE, GATE_DRIFT_KEY/_SECRET,
BITGET_DRIFT_KEY/_SECRET/_PASSPHRASE, HL_DRIFT_ADDRESS/_SECRET.

  python trader.py run --dir /data/drift          # main loop (nohup ... &)
  python trader.py status|report --dir /data/drift
  python trader.py stop|resume|reset-day|flatten --dir /data/drift   (reset-day [--start X] = clear today's day-loss halt + re-base day start equity, then restart)
  python trader.py check --dir /data/drift        # read-only: public reach per venue, signed balance where keys exist
  python trader.py books                          # is each paper book running? (+ the feed process)
  python trader.py serve                          # read-only feed of the books for the dashboard ([::]:8090/api/feed)

Stdlib only (runs on a plain python:3.12-slim machine). All connections are forced to IPv4 so they leave through
the app's static egress IPv4 (the address the API keys are locked to).
Shared accounts (DRIFT_ALLOC "gate=300"): in live mode sizing and the day-loss base use only min(account equity,
allocation + this book's realised live P&L); a contract where the account already holds a position this book didn't
open is skipped (one-way mode would net it, and set-leverage would change it); stop/flatten only touch this book's
own positions.

Fade book (DRIFT_MODE=fade; Jerome 12-09 after the first fundlive read showed the run-in leg losing on real books;
LIVE allowed since 12-09 ~21:00 UTC for the first $1k on Bitget, DRIFT_MAX_OPEN=2): no run-in leg; open the fade side at T + DRIFT_FLIP_S, close at T + DRIFT_EXIT_S
(e.g. 300 or 900). Run it in its own --dir beside the BOTH book. DRIFT_SIDE=short|long keeps only fades opening on
that side (short = negative-funding coins).
DRIFT_DIR=follow (12-14, Jerome) opens the funding RECEIVING side instead (negative funding -> long) at T + DRIFT_FLIP_S,
with DRIFT_TP_PCT take profit + DRIFT_STOP_PCT stop (book watch + exchange TP/SL on Bybit / Bitget), DRIFT_EXIT_S cap.

Log: DIR/trades.jsonl (one line per action), DIR/state.json (equity, open positions, day P&L)."""
from __future__ import annotations

import argparse
import hashlib
import heapq
import hmac
import itertools
import json
import shutil
import math
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(HERE, "..", "research", "flushfade")):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.insert(0, p)
import fundlive  # noqa: E402  (Feed: funding candidates + books on every venue)

_IV = {}            # (venue, sym) -> (read time, hours)
_IV_LOCK = threading.Lock()


def _iv_bitget(sym):
    d = fundlive.get(f"https://api.bitget.com/api/v2/mix/market/current-fund-rate?symbol={sym}"
                     f"&productType=USDT-FUTURES") or {}
    x = (d.get("data") or [{}])[0]
    try:
        h = float(x.get("fundingRateInterval") or 0)
    except (TypeError, ValueError):
        h = 0
    if h > 0:
        return h
    # fallback: gap between the two latest settlements
    d = fundlive.get(f"https://api.bitget.com/api/v2/mix/market/history-fund-rate?symbol={sym}"
                     f"&productType=USDT-FUTURES&pageSize=2") or {}
    ts = sorted(int(float(r.get("fundingTime") or 0)) for r in d.get("data") or [])
    return (ts[-1] - ts[-2]) / 3.6e6 if len(ts) >= 2 and ts[-2] > 0 else 0


def _iv_bybit(sym):
    """12-10: Bybit instruments-info fundingInterval (minutes) -> hours."""
    d = fundlive.get(f"https://api.bybit.com/v5/market/instruments-info?category=linear&symbol={sym}") or {}
    x = ((d.get("result") or {}).get("list") or [{}])[0]
    try:
        return float(x.get("fundingInterval") or 0) / 60.0
    except (TypeError, ValueError):
        return 0


def _iv_mexc(sym):
    """12-27: MEXC public funding_rate collectCycle (hours)."""
    d = fundlive.get(f"https://contract.mexc.com/api/v1/contract/funding_rate/{sym}") or {}
    try:
        return float((d.get("data") or {}).get("collectCycle") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


IV_READERS = {"bitget": _iv_bitget, "bybit": _iv_bybit, "hl": lambda s: 1.0, "mexc": _iv_mexc}


def interval_h(v, sym, ttl=300):
    """Funding interval in hours for a coin (0/None = unknown). 12-10: DRIFT_MIN_INTERVAL_H filter."""
    fn = IV_READERS.get(v)
    if fn is None:
        return None
    with _IV_LOCK:
        c = _IV.get((v, sym))
    if c and time.time() - c[0] < ttl and c[1] > 0:
        return c[1]
    try:
        h = fn(sym)
    except Exception:  # noqa: BLE001
        h = 0
    with _IV_LOCK:
        _IV[(v, sym)] = (time.time(), h)
    return h or None
import fundxv  # noqa: E402  (FEES)


# ---------------------------------------------------------------- per-coin taker fees (12-10, Jerome)
# Bybit charges some coins more than its standard taker rate (SAPIEN 0.11% vs 0.055%: the first live SAPIEN round trip
# paid ~2x the fee the paper books booked). Paper fills book the coin's real rate, and a coin above the venue's standard
# rate needs a higher funding bar: bar + 2 x (coin taker - standard taker), i.e. the extra round-trip fee in % (Jerome
# 12-10: "they should probably need a higher bar"; standard-fee coins keep the plain bar).
FEE_TTL_S = 3600
_FEE, _FEE_LOCK = {}, threading.Lock()


def _fees_bybit(env):
    k, s = env.get("BYBIT_DRIFT_KEY"), env.get("BYBIT_DRIFT_SECRET")
    if not (k and s):
        return {}
    d = BybitExec(k, s, None, 3)._req("GET", "/v5/account/fee-rate", {"category": "linear"})
    return {r["symbol"]: _f(r.get("takerFeeRate"), None) for r in d.get("list") or [] if r.get("symbol")}


def _fees_bitget(env):
    _c, d = http_json("GET", "https://api.bitget.com/api/v2/mix/market/contracts?productType=USDT-FUTURES")
    return {r["symbol"]: _f(r.get("takerFeeRate"), None) for r in (d or {}).get("data") or [] if r.get("symbol")}


# 12-28: MEXC charged 0.08% taker on all three fundtest opens (0.004725 on $5.91, 0.004796 on $6.00, 0.004677 on
# $5.85) vs the 0.02% (fundxv.FEES) every MEXC paper fill booked before. Paper fills now book the measured rate (or the
# contract's published takerFeeRate if higher); DRIFT_MEXC_TAKER overrides. The funding bar is NOT raised for it:
# fee_extra_bar measures from this floor, so only coins above 0.08% get a higher bar (a bar change is Jerome's call).
VENUE_FEE_FLOOR = {"mexc": float(os.environ.get("DRIFT_MEXC_TAKER") or 0.0008)}


def _fees_mexc(env):
    _c, d = http_json("GET", "https://contract.mexc.com/api/v1/contract/detail")
    fl = VENUE_FEE_FLOOR["mexc"]
    rows = (d or {}).get("data") or []
    return {r["symbol"]: max(fl, _f(r.get("takerFeeRate"))) for r in rows if isinstance(r, dict) and r.get("symbol")}


FEE_READERS = {"bybit": _fees_bybit, "bitget": _fees_bitget, "mexc": _fees_mexc}


def venue_fee(v):
    """Standard taker rate used when a coin's own rate is unknown: the measured floor where there is one."""
    return max(fundxv.FEES.get(v, 0.0006), VENUE_FEE_FLOOR.get(v, 0.0))


def coin_fee(v, sym, env=None, ttl=FEE_TTL_S):
    """Taker fee rate (fraction) for one coin; the venue's standard rate when unknown."""
    std = venue_fee(v)
    fn = FEE_READERS.get(v)
    if fn is None:
        return std
    with _FEE_LOCK:
        c = _FEE.get(v)
    if not c or time.time() - c[0] >= ttl:
        try:
            m = fn(os.environ if env is None else env)
        except Exception:  # noqa: BLE001
            m = None
        if m or not c:        # keep the last good table when a refresh fails
            c = (time.time() if m else time.time() - ttl + 300, m or {})
            with _FEE_LOCK:
                _FEE[v] = c
    r = c[1].get(sym)
    return r if r and r > 0 else std


def fee_extra_bar(v, sym):
    """Extra funding bar in % for a coin whose taker rate is above the venue standard (0 otherwise)."""
    return max(0.0, 2 * (coin_fee(v, sym) - venue_fee(v))) * 100

LIVE_CONFIRM = "I_ACCEPT_TOTAL_LOSS_RISK"
VENUES = ["bybit", "okx", "gate", "mexc", "bitget", "hl"]
DEFAULT_VENUES = [v for v in VENUES if v != "okx"]   # Jerome 12-09: OKX left out for now (DRIFT_VENUES adds it back)


# ---------------------------------------------------------------- IPv4 only (static egress IP is the IPv4)
_orig_gai = socket.getaddrinfo


def _gai4(host, port, family=0, *a, **k):
    return _orig_gai(host, port, socket.AF_INET, *a, **k)


def force_ipv4():
    socket.getaddrinfo = _gai4


# ---------------------------------------------------------------- config
def env_f(env, k, d):
    try:
        return float(env.get(k, d))
    except (TypeError, ValueError):
        return float(d)


class Cfg:
    def __init__(self, env=os.environ):
        self.thr = env_f(env, "DRIFT_THR", 1.0)                       # |f| in % at the settlement
        self.venue_thr = env.get("DRIFT_VENUE_THR", "")               # e.g. "hl=0.1"
        self.venues = [v for v in env.get("DRIFT_VENUES", ",".join(DEFAULT_VENUES)).split(",") if v]
        self.lead_s = env_f(env, "DRIFT_LEAD_S", 900)                 # enter T - 15 min
        self.min_lead_s = env_f(env, "DRIFT_MIN_LEAD_S", 120)         # found later than T - 2 min: skip
        self.flip_s = env_f(env, "DRIFT_FLIP_S", 1)                   # flip at T + 1 s
        self.exit_s = env_f(env, "DRIFT_EXIT_S", 120)                 # close at T + 2 min
        # DRIFT_MODE: "both" (default, the rule above) or "fade" = PAPER-ONLY test (Jerome 12-09 after the first
        # fundlive read): no run-in leg; open the fade side at T + DRIFT_FLIP_S, close at T + DRIFT_EXIT_S
        self.mode = env.get("DRIFT_MODE", "both").strip().lower()
        if self.mode not in ("both", "fade"):
            raise SystemExit(f"DRIFT_MODE must be both or fade, not {self.mode!r}")
        # DRIFT_SIDE (fade mode): "both" (default), "short" or "long" = only fades that open on that side
        # (Jerome 12-09: short-only 15 min fade paper book = negative-funding coins only)
        self.side = env.get("DRIFT_SIDE", "both").strip().lower()
        if self.side not in ("both", "short", "long"):
            raise SystemExit(f"DRIFT_SIDE must be both, short or long, not {self.side!r}")
        if self.side != "both" and self.mode != "fade":
            raise SystemExit("DRIFT_SIDE only applies with DRIFT_MODE=fade")
        # DRIFT_DIR (fade mode, 12-14 Jerome after the short-fade squeezes: 'reverse it'): "fade" (default) opens
        # against the funding receiver at T + DRIFT_FLIP_S; "follow" opens the RECEIVING side instead (negative
        # funding -> LONG), still after T (no funding collected). DRIFT_EXIT_S is then the time cap.
        self.dir = env.get("DRIFT_DIR", "fade").strip().lower()
        if self.dir not in ("fade", "follow"):
            raise SystemExit(f"DRIFT_DIR must be fade or follow, not {self.dir!r}")
        if self.dir != "fade" and self.mode != "fade":
            raise SystemExit("DRIFT_DIR only applies with DRIFT_MODE=fade")
        # DRIFT_TP_PCT: take profit at +X% from the fill (0 = off). Book watch closes on it; Bybit gets takeProfit on
        # the position, Bitget presetStopSurplusPrice on the opening order (12-14 Jerome: +8% TP / -4% stop)
        self.tp_pct = env_f(env, "DRIFT_TP_PCT", 0)
        self.lev = env_f(env, "DRIFT_LEV", 3)
        self.size_x = env_f(env, "DRIFT_SIZE_X", 2.0)                 # notional = 2 x venue equity ($1k -> $2k)
        self.max_notional = env_f(env, "DRIFT_MAX_NOTIONAL", 1000)   # Jerome 12-09: run at full edge; $1k/trade
        self.min_notional = env_f(env, "DRIFT_MIN_NOTIONAL", 200)
        self.slip_cap = env_f(env, "DRIFT_SLIP_CAP", 0.25)            # % book walk allowed (1x entry, 2x flip)
        self.stop_pct = env_f(env, "DRIFT_STOP_PCT", 8)               # % adverse move per leg
        self.stop_poll_s = env_f(env, "DRIFT_STOP_POLL_S", 2)
        self.day_loss_pct = env_f(env, "DRIFT_DAY_LOSS_PCT", 10)
        self.start_eq = env_f(env, "DRIFT_START_EQ", 1000)            # paper equity per venue
        self.min_turn = env_f(env, "DRIFT_MIN_TURN", 2e6)             # 24 h turnover floor (fundlive default)
        self.every = env_f(env, "DRIFT_REFRESH_S", 60)
        # BOTH: the run leg must be FILLED at least this many seconds before T to count the funding (paper credits it
        # only then; Jerome 12-09 short-lead books, e.g. DRIFT_LEAD_S=10: a late fill misses the snapshot)
        self.fund_guard_s = env_f(env, "DRIFT_FUND_GUARD_S", 0)
        self.real = env.get("DRIFT_LIVE_CONFIRM") == LIVE_CONFIRM
        # DRIFT_MAX_OPEN: most open trades per venue at once (0 = no cap). 12-09 Jerome: first live capital = $1k on
        # Bitget in the 15 min fade book at 3x -> 2 trades of $1k. When more settle at the same time than slots are
        # free, the biggest |f| wins (the rest are skipped 'max open').
        self.max_open = int(env_f(env, "DRIFT_MAX_OPEN", 0))
        # DRIFT_MIN_INTERVAL_H: trade only coins whose funding interval is at least this many hours (0 = all).
        # 12-10 Jerome: stop 1 h funding coins trading live (IOTX hourly lost, KAT 4 h won) -> live + twin run 4.
        # Interval unknown -> skipped (fails closed). Read per coin from the venue (interval_h), cached 300 s.
        self.min_interval_h = env_f(env, "DRIFT_MIN_INTERVAL_H", 0)
        # DRIFT_HOURLY_THR (%, 0 = off): entry bar for coins whose funding settles every hour (interval <= 1 h);
        # every other coin keeps DRIFT_THR / DRIFT_VENUE_THR. 12-11 Jerome: hourly bar 0.3%, 4 h+ stays 0.5%.
        # Interval unknown -> the normal bar.
        self.hourly_thr = env_f(env, "DRIFT_HOURLY_THR", 0)
        # DRIFT_ALLOC "gate=300,okx=1000": live equity this book may use per venue (start value; realised drift P&L
        # is added, so it compounds). For accounts shared with other books (Jerome 12-09: Gate main account also
        # holds the shortbook's fallback money): sizing and the day-loss base never see the rest of the account.
        self.alloc = {}
        for kv in env.get("DRIFT_ALLOC", "").split(","):
            if "=" in kv:
                self.alloc[kv.split("=")[0].strip()] = float(kv.split("=")[1])

    def thr_for(self, v):
        for kv in self.venue_thr.split(","):
            if "=" in kv and kv.split("=")[0].strip() == v:
                return float(kv.split("=")[1])
        return self.thr

    def open_side(self, f):
        """Side the book opens for funding f: BOTH's run leg / fade = against the receiver, follow = the receiver."""
        recv = -1 if f > 0 else 1
        if self.mode != "fade":
            return recv
        return recv if self.dir == "follow" else -recv

    def base_bar(self, v, sym, f=None):
        """Entry bar in % before the coin-fee extra: DRIFT_HOURLY_THR for hourly coins (12-11), else thr_for(v).
        With f given, the interval is read only when it can change the answer (|f| between the two bars)."""
        b = self.thr_for(v)
        if self.hourly_thr <= 0 or self.hourly_thr == b:
            return b
        if f is not None and abs(f) * 100 >= max(b, self.hourly_thr):
            return min(b, self.hourly_thr)          # clears both bars: no interval read needed
        if f is not None and abs(f) * 100 < min(b, self.hourly_thr):
            return min(b, self.hourly_thr)          # under both bars
        iv = interval_h(v, sym)
        return self.hourly_thr if iv and iv <= 1.01 else b


# ---------------------------------------------------------------- book maths
def mid_of(bk):
    b, a = bk
    return (b[0][0] + a[0][0]) / 2


def vwap(levels, usd):
    return fundlive.vwap(levels, usd)


def walk_pct(bk, side, usd):
    """% the VWAP for usd sits beyond mid on side (+1 buy at asks, -1 sell at bids); None if the book is too short."""
    m = mid_of(bk)
    p = vwap(bk[1] if side > 0 else bk[0], usd)
    if p is None or m <= 0:
        return None
    return (p / m - 1) * 100 * side


def depth_cap(bk, side, cap_pct, hi=1e6):
    """Largest notional n with walk(side, n) <= cap AND walk(-side, 2n) <= cap (the flip), by bisection."""
    def ok(n):
        w1, w2 = walk_pct(bk, side, n), walk_pct(bk, -side, 2 * n)
        return w1 is not None and w2 is not None and w1 <= cap_pct and w2 <= cap_pct
    lo, top = 0.0, hi
    if not ok(1.0):
        return 0.0
    for _ in range(40):
        m = (lo + top) / 2
        lo, top = (m, top) if ok(m) else (lo, m)
        if top - lo < 1:
            break
    return lo


def size_trade(cfg, equity, free, bk, side):
    """-> (notional, reason). reason is '' when the trade is taken."""
    cap = depth_cap(bk, side, cfg.slip_cap, hi=cfg.max_notional * 2)
    n = min(cfg.size_x * equity, cap, cfg.max_notional)
    if n < cfg.min_notional:
        return 0.0, f"size ${n:,.0f} < min (equity ${equity:,.0f}, depth cap ${cap:,.0f})"
    room = max(free, 0.0) * MARGIN_USE * cfg.lev      # 12-09 Jerome (no trade cap): shrink to the margin left
    if n > room:
        if room < cfg.min_notional:
            return 0.0, f"margin full (needs ${n / cfg.lev:,.0f}, free ${free:,.0f})"
        n = room
    return n, ""


def split_sizes(caps, room, min_n):
    """12-10 Jerome: several entries at one settlement share the usable notional EVENLY (spread the risk, use the
    capital) instead of filling by priority. caps = per-trade ceilings (max notional, size_x x equity, depth cap) in
    priority order; room = usable notional (free margin x MARGIN_USE x lev). Water-fill: equal shares, a trade capped
    below its share keeps its cap and the rest is shared again. If a share is under min_n, the weakest (last) trade is
    dropped and the split redone. -> list of notionals (0 = dropped), same order."""
    k = len(caps)
    while k:
        live, left, out = list(range(k)), max(room, 0.0), [0.0] * len(caps)
        while live:
            share = left / len(live)
            small = [i for i in live if caps[i] <= share]
            if not small:
                for i in live:
                    out[i] = share
                break
            for i in small:
                out[i] = caps[i]
                left -= caps[i]
            live = [i for i in live if i not in small]
        if min(out[:k]) >= min_n:
            return out
        k -= 1
    return [0.0] * len(caps)


_OID = itertools.count()
FIRE_MAX = 10         # entries sent at once per settlement batch (Bitget place-order limit is 10/s per account)
PREP_S = 15.0        # 12-10: pre-T reads this long before the T+1 s entry (live fade)
PREP_MAX_AGE_S = 60.0  # a prep read older than this is redone on the entry path
EXIT_GRACE_S = 20.0    # 12-10 watchdog: an open position this long past its flip/close time gets the action re-queued
EXIT_RETRY_S = 15.0    # ... at most once per this many seconds per trade
MARGIN_USE = 0.9      # use at most 90% of the free margin for a new trade (fees, rounding, exchange margin buffer)


def stop_px(entry, side, pct):
    return entry * (1 - pct / 100) if side > 0 else entry * (1 + pct / 100)


def tp_px(entry, side, pct):
    """Take-profit price +pct% in the trade's favour (None when pct is 0 = off)."""
    if not pct:
        return None
    return entry * (1 + pct / 100) if side > 0 else entry * (1 - pct / 100)


# ---------------------------------------------------------------- executors
class PaperExec:
    """Fills at the live book VWAP (side +1 buy at asks, -1 sell at bids) + venue taker fee. No keys."""
    live = False

    def __init__(self, venue, feed, equity):
        self.v, self.feed, self.eq = venue, feed, equity

    def equity(self):
        return self.eq

    def book(self, sym):
        return self.feed.book(self.v, sym)

    def market(self, sym, side, usd, bk=None):
        bk = bk or self.book(sym)
        if not bk:
            raise RuntimeError("no book")
        px = vwap(bk[1] if side > 0 else bk[0], usd)
        if px is None:
            raise RuntimeError(f"book too short for ${usd:,.0f}")
        return {"px": px, "qty": usd / px, "fee": usd * coin_fee(self.v, sym)}

    def set_stop(self, sym, side, px, tp=None):
        return None


class LiveError(Exception):
    pass


def _f(x, d=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def http_json(method, url, headers=None, body=None, timeout=8):
    req = urllib.request.Request(url, data=body.encode() if body else None, method=method,
                                 headers=headers or {"User-Agent": "mzfq-drift"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except ValueError:
            return e.code, {}
    except Exception as e:  # noqa: BLE001  (network error: fail soft, callers see retCode missing)
        return 0, {"_err": str(e)[:120]}


import http.client as _hc  # noqa: E402
import urllib.parse as _up  # noqa: E402

_KEEP, _KEEP_LOCK, KEEP_IDLE_S = {}, threading.Lock(), 25.0


def _keep_take(host):
    with _KEEP_LOCK:
        lst = _KEEP.get(host) or []
        while lst:
            conn, last = lst.pop()
            if time.time() - last < KEEP_IDLE_S:
                return conn
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
    return None


def _keep_give(host, conn):
    with _KEEP_LOCK:
        _KEEP.setdefault(host, []).append((conn, time.time()))


def http_keep(method, url, headers=None, body=None, timeout=8):
    """12-10 (Jerome: entries faster): like http_json but reuses kept-alive HTTPS connections per host, so a signed call
    costs one round trip instead of a fresh TCP + TLS handshake (~3-4 round trips, syd -> exchange). A reused
    connection that fails is retried ONCE on a fresh one: safe for order POSTs too, because every order carries a unique
    client order id (orderLinkId / clientOid) and the venue rejects a duplicate."""
    u = _up.urlsplit(url)
    path = u.path + (f"?{u.query}" if u.query else "")
    data = body.encode() if body else None
    hdr = headers or {"User-Agent": "mzfq-drift"}
    for attempt in (0, 1):
        conn = _keep_take(u.netloc) if attempt == 0 else None
        reused = conn is not None
        conn = conn or _hc.HTTPSConnection(u.netloc, timeout=timeout)
        try:
            conn.request(method, path, body=data, headers=hdr)
            r = conn.getresponse()
            raw = r.read()
            status = r.status
        except Exception as e:  # noqa: BLE001
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            if reused:
                continue
            return 0, {"_err": str(e)[:120]}
        if r.will_close:
            conn.close()
        else:
            _keep_give(u.netloc, conn)
        try:
            return status, json.loads(raw.decode() or "{}")
        except ValueError:
            return status, {}
    return 0, {"_err": "keep-alive retry failed"}


class BybitExec:
    """Bybit v5 linear, one-way mode (positionIdx 0), isolated DRIFT_LEV x. REAL MONEY."""
    live = True
    B = "https://api.bybit.com"
    RECV = "5000"

    def __init__(self, key, secret, feed, lev, http=http_keep, now=time.time):
        self.key, self.secret, self.feed, self.lev = key, secret, feed, lev
        self.http, self.now = http, now
        self.v = "bybit"
        self._lot = {}
        self._lev_set = set()

    def _req(self, method, path, params=None, ok=(0,)):
        ts = str(int(self.now() * 1000))
        if method == "GET":
            qs = urllib.parse.urlencode(params or {})
            payload, url, body = qs, self.B + path + (f"?{qs}" if qs else ""), None
        else:
            body = json.dumps(params or {}, separators=(",", ":"))
            payload, url = body, self.B + path
        sign = hmac.new(self.secret.encode(), (ts + self.key + self.RECV + payload).encode(), hashlib.sha256).hexdigest()
        h = {"X-BAPI-API-KEY": self.key, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": self.RECV, "X-BAPI-SIGN": sign,
             "Content-Type": "application/json", "User-Agent": "mzfq-drift"}
        code, d = self.http(method, url, h, body)
        if d.get("retCode") not in ok:
            raise LiveError(f"bybit {path}: HTTP {code} {d.get('retCode')} {d.get('retMsg')}")
        return d.get("result") or {}

    def equity(self):
        d = self._req("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        return _f((d.get("list") or [{}])[0].get("totalEquity"))

    def account(self):
        return self._req("GET", "/v5/account/info")

    def available(self):
        """12-10: free margin. totalAvailableBalance (cross/portfolio); in ISOLATED_MARGIN Bybit leaves the
        account-level fields empty, so fall back to the USDT coin row: wallet balance - position IM - order IM."""
        d = self._req("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        a = (d.get("list") or [{}])[0]
        if str(a.get("totalAvailableBalance") or "").strip():
            return _f(a.get("totalAvailableBalance"))
        for c in a.get("coin") or []:
            if c.get("coin") == "USDT":
                return _f(c.get("walletBalance")) - _f(c.get("totalPositionIM")) - _f(c.get("totalOrderIM"))
        raise LiveError("bybit available: no USDT row")

    def probe_order(self, sym="DOGEUSDT", far=0.85):
        """12-10 order-permission probe (like bitget-probe): account margin mode + equity + free margin, then ONE
        post-only limit BUY of the minimum size at `far` x last (15% under market: cannot fill; Bybit rejects limit
        prices too far from mark), one-way positionIdx 0 (the executor's mode), cancelled at once, then the open-order
        count. Changes no settings (no leverage / margin-mode call)."""
        out = []
        try:
            acct = self.account()
            out.append(("account", {k: acct.get(k) for k in ("unifiedMarginStatus", "marginMode", "isMasterTrader")}))
            ok = acct.get("marginMode") == "ISOLATED_MARGIN"
            out.append(("margin mode check", "OK (ISOLATED_MARGIN)" if ok else
                        f"NOT READY: {acct.get('marginMode')} -> set the account to Isolated Margin before live"))
            out.append(("equity", self.equity()))
            try:
                out.append(("available", self.available()))
            except LiveError as e:
                out.append(("available", str(e)))
        except LiveError as e:
            out.append(("account", str(e)))
            return out
        code, tk = self.http("GET", f"{self.B}/v5/market/tickers?category=linear&symbol={sym}", None, None)
        last = _f((((tk or {}).get("result") or {}).get("list") or [{}])[0].get("lastPrice"))
        if not last:
            out.append(("abort", f"no last price (HTTP {code})"))
            return out
        step, mn, mnot = self.lot(sym)
        d = self._req("GET", "/v5/market/instruments-info", {"category": "linear", "symbol": sym})
        tick = _f((((d.get("list") or [{}])[0]).get("priceFilter") or {}).get("tickSize"), 1e-5)
        px = math.floor(last * far / tick) * tick
        qty = max(mn, math.ceil(mnot * 1.1 / px / step) * step) if step else mnot * 1.1 / px
        link = f"mzfqprobe{int(self.now())}"
        body = {"category": "linear", "symbol": sym, "side": "Buy", "orderType": "Limit", "qty": f"{qty:.12g}",
                "price": f"{px:.12g}", "timeInForce": "PostOnly", "orderLinkId": link, "positionIdx": 0}
        out.append(("order", {"last": last, "price": body["price"], "qty": body["qty"]}))
        try:
            r = self._req("POST", "/v5/order/create", body)
            out.append(("placed", {"orderId": r.get("orderId")}))
        except LiveError as e:
            out.append(("placed", f"REJECTED: {e}"))
            return out
        try:
            self._req("POST", "/v5/order/cancel", {"category": "linear", "symbol": sym, "orderLinkId": link})
            out.append(("cancel", "ok"))
        except LiveError as e:
            out.append(("cancel", f"FAILED: {e} -> cancel {sym} by hand in the Bybit app"))
        d = self._req("GET", "/v5/order/realtime", {"category": "linear", "symbol": sym})
        out.append(("open orders on " + sym, len(d.get("list") or [])))
        return out

    def book(self, sym):
        return self.feed.book("bybit", sym)

    def lot(self, sym):
        if sym not in self._lot:
            d = self._req("GET", "/v5/market/instruments-info", {"category": "linear", "symbol": sym})
            f = ((d.get("list") or [{}])[0].get("lotSizeFilter")) or {}
            self._lot[sym] = (_f(f.get("qtyStep")), _f(f.get("minOrderQty")), _f(f.get("minNotionalValue"), 5.0))
        return self._lot[sym]

    def prepare(self, sym):
        """Isolated (account-wide on unified: must already be ISOLATED_MARGIN) + leverage, once per symbol."""
        if sym in self._lev_set:
            return
        acct = self.account()
        if int(_f(acct.get("unifiedMarginStatus"), 1)) > 1 and acct.get("marginMode") != "ISOLATED_MARGIN":
            raise LiveError(f"bybit margin mode {acct.get('marginMode')}, not ISOLATED_MARGIN")
        L = f"{self.lev:g}"
        self._req("POST", "/v5/position/set-leverage", {"category": "linear", "symbol": sym, "buyLeverage": L,
                                                        "sellLeverage": L}, ok=(0, 110043))
        self._lev_set.add(sym)

    def position(self, sym):
        d = self._req("GET", "/v5/position/list", {"category": "linear", "symbol": sym})
        q = 0.0
        for p in d.get("list") or []:
            q += _f(p.get("size")) * (1 if p.get("side") == "Buy" else -1 if p.get("side") == "Sell" else 0)
        return q

    def _order(self, link, sym=None):
        # 12-10: Bybit's open-order endpoint needs symbol (or baseCoin/settleCoin) for linear; without it the
        # read errors AFTER the market order was placed -> untracked position. Always send the symbol.
        q = {"category": "linear", "orderLinkId": link}
        if sym:
            q["symbol"] = sym
        else:
            q["settleCoin"] = "USDT"
        for path in ("/v5/order/realtime", "/v5/order/history"):
            d = self._req("GET", path, q)
            if d.get("list"):
                o = d["list"][0]
                return {"status": o.get("orderStatus"), "qty": _f(o.get("cumExecQty")), "px": _f(o.get("avgPrice")),
                        "fee": _f(o.get("cumExecFee")), "t_ex": _f(o.get("updatedTime")) / 1000 or None}
        return None

    def market(self, sym, side, usd, bk=None, qty=None, reduce=False, link=None):
        """Market order; usd -> qty at the book mid unless qty is given. Returns the fill read back by link id."""
        self.prepare(sym)
        step, mn, mnot = self.lot(sym)
        bk = bk or self.book(sym)
        m = mid_of(bk) if bk else 0
        if qty is None:
            if m <= 0:
                raise LiveError(f"bybit {sym}: no price")
            qty = math.floor(usd / m / step + 1e-9) * step if step else usd / m
        if qty < mn or qty * (m or 1) < mnot:
            raise LiveError(f"bybit {sym}: qty {qty} below minimum ({mn}, ${mnot})")
        link = link or f"dr{int(self.now() * 1000)}{next(_OID) % 1000:03d}"   # unique when sent at once
        p = {"category": "linear", "symbol": sym, "side": "Buy" if side > 0 else "Sell", "orderType": "Market",
             "qty": f"{qty:.12g}", "orderLinkId": link, "positionIdx": 0}
        if reduce:
            p["reduceOnly"] = True
        try:
            self._req("POST", "/v5/order/create", p)
        except LiveError:
            if not self._order(link, sym):
                raise
        t0 = self.now()
        while True:
            o = self._order(link, sym)
            if o and o["status"] in ("Filled", "PartiallyFilledCanceled", "Cancelled", "Rejected", "Deactivated"):
                break
            if self.now() - t0 > 5:
                break
            time.sleep(0.05)
        if not o or o["qty"] <= 0:
            raise LiveError(f"bybit {sym}: order {link} not filled ({o})")
        return o

    def tick(self, sym):
        k = "tick|" + sym
        if k not in self._lot:
            d = self._req("GET", "/v5/market/instruments-info", {"category": "linear", "symbol": sym})
            self._lot[k] = _f((((d.get("list") or [{}])[0]).get("priceFilter") or {}).get("tickSize"))
        return self._lot[k]

    def set_stop(self, sym, side, px, tp=None):
        t = self.tick(sym)                       # 12-10: stop price on the symbol's tick grid
        if t:
            px = round(round(px / t) * t, 12)
            tp = round(round(tp / t) * t, 12) if tp else tp
        body = {"category": "linear", "symbol": sym, "positionIdx": 0, "tpslMode": "Full", "stopLoss": f"{px:.10g}",
                "slTriggerBy": "MarkPrice"}
        if tp:                                   # 12-14: take profit on the same position call
            body.update({"takeProfit": f"{tp:.10g}", "tpTriggerBy": "MarkPrice"})
        return self._req("POST", "/v5/position/trading-stop", body, ok=(0, 34040))


class MexcRead:
    """MEXC contract API, READ-ONLY for now (key check from the static IP). Orders are not built yet: MEXC's futures
    order endpoint is closed to most accounts, so the venue stays skipped in live mode until a test order passes.
    Signature = HMAC-SHA256(secret, accessKey + Request-Time(ms) + sorted query string)."""
    live = False
    B = "https://contract.mexc.com"

    def __init__(self, key, secret, http=http_json, now=time.time):
        self.key, self.secret, self.http, self.now = key, secret, http, now
        self.v = "mexc"

    def _get(self, path, params=None):
        qs = "&".join(f"{k}={params[k]}" for k in sorted(params or {}))
        ts = str(int(self.now() * 1000))
        sign = hmac.new(self.secret.encode(), (self.key + ts + qs).encode(), hashlib.sha256).hexdigest()
        h = {"ApiKey": self.key, "Request-Time": ts, "Signature": sign, "Content-Type": "application/json",
             "User-Agent": "mzfq-drift"}
        code, d = self.http("GET", self.B + path + (f"?{qs}" if qs else ""), h, None)
        if not d.get("success"):
            raise LiveError(f"mexc {path}: HTTP {code} {d.get('code')} {d.get('message')}")
        return d.get("data")

    def equity(self):
        for a in self._get("/api/v1/private/account/assets") or []:
            if a.get("currency") == "USDT":
                return _f(a.get("equity"))
        return 0.0

    def account(self):
        pos = self._get("/api/v1/private/position/open_positions") or []
        return {"marginMode": "n/a", "unifiedMarginStatus": f"{len(pos)} open positions"}

    def _post(self, path, body):
        """Signed POST: signature = HMAC-SHA256(secret, accessKey + Request-Time + raw JSON body). Returns the raw
        reply (no raise) so the probe can show MEXC's own code/message."""
        raw = json.dumps(body, separators=(",", ":"))
        ts = str(int(self.now() * 1000))
        sign = hmac.new(self.secret.encode(), (self.key + ts + raw).encode(), hashlib.sha256).hexdigest()
        h = {"ApiKey": self.key, "Request-Time": ts, "Signature": sign, "Content-Type": "application/json",
             "User-Agent": "mzfq-drift"}
        return self.http("POST", self.B + path, h, raw)

    def probe_order(self, sym="DOGE_USDT", far=0.5, lev=3):
        """Order-permission probe (Jerome 12-09): ONE post-only limit LONG of the minimum size at `far` x the last
        price (50% below market: cannot fill), cancelled at once if MEXC accepts it. With $0 futures balance the
        expected 'works' answer is an insufficient-balance rejection; a permission rejection means the futures order
        API is closed to this account. Returns a list of (step, result) lines."""
        out = []
        _, det = self.http("GET", f"{self.B}/api/v1/contract/detail?symbol={sym}", None, None)
        d = (det or {}).get("data") or {}
        out.append(("contract", {k: d.get(k) for k in ("symbol", "contractSize", "priceUnit", "minVol", "apiAllowed")}))
        _, tk = self.http("GET", f"{self.B}/api/v1/contract/ticker?symbol={sym}", None, None)
        last = _f(((tk or {}).get("data") or {}).get("lastPrice"))
        unit = _f(d.get("priceUnit")) or 0.00001
        if not last or not d:
            out.append(("abort", "no contract detail / last price"))
            return out
        px = round(round(last * far / unit) * unit, 10)
        try:
            pm = self._get("/api/v1/private/position/position_mode")
        except LiveError as e:
            pm = None
            out.append(("position_mode", str(e)))
        body = {"symbol": sym, "price": px, "vol": _f(d.get("minVol")) or 1, "leverage": int(lev), "side": 1,
                "type": 2, "openType": 1, "externalOid": f"mzfq-probe-{int(self.now())}"}
        if pm in (1, 2):
            body["positionMode"] = pm
        out.append(("order", {"last": last, **body}))
        code, r = self._post("/api/v1/private/order/create", body)
        out.append(("order reply", {"http": code, "success": r.get("success"), "code": r.get("code"),
                                    "message": r.get("message"), "data": r.get("data")}))
        oid = (r.get("data") or {}).get("orderId") if isinstance(r.get("data"), dict) else None
        if r.get("success") and oid:
            code, c = self._post("/api/v1/private/order/cancel", [int(oid)])
            out.append(("cancel reply", {"http": code, "success": c.get("success"), "code": c.get("code"),
                                         "data": c.get("data")}))
        return out


class MexcExec(MexcRead):
    """MEXC contract (USDT-M perps), isolated DRIFT_LEV x. REAL MONEY. 12-27 Jerome: 'let's go live on mexc' (fade15
    paper: MEXC the best venue). Sizes are in contracts (vol x contractSize = coins). Works in hedge mode (positionMode
    1, the 12-09 probe account; close a short = side 2) and one-way mode (2; reduceOnly on closes). The 8% stop rides
    on the opening order (stopLossPrice, fair-price trigger), like Bitget's preset stop; the trader watches the mid too.
    Order create is limited to 4 per 2 s, so creates are spaced ORDER_GAP_S apart (a batch of N entries takes ~N/2 s).
    After a close, `funding_between` reads the funding MEXC actually booked on that position (funding_records) so the
    trade's net carries it (MEXC's settlement snapshot is fuzzy by up to ~15 s, so a short opened at T+1 s may be
    charged the funding it fades). Keys MEXC_DRIFT_KEY / _SECRET (Order Placing permission, IP-locked)."""
    live = True
    preset_stop = True
    ORDER_GAP_S = 0.55

    def __init__(self, key, secret, feed, lev, http=http_keep, now=time.time, sleep=time.sleep):
        super().__init__(key, secret, http=http, now=now)
        self.feed, self.lev, self.sleep = feed, lev, sleep
        self._spec, self._mode, self._olock, self._last_order = {}, None, threading.Lock(), 0.0

    def _req(self, method, path, params=None):
        if method == "GET":
            return self._get(path, params)
        code, d = self._post(path, params)
        if not d.get("success"):
            raise LiveError(f"mexc {path}: HTTP {code} {d.get('code')} {d.get('message')}")
        return d.get("data")

    def book(self, sym):
        """Live book from the feed; without a feed (mexc-fundtest) the public ticker's best bid / ask. 12-28: the
        fundtest built MexcExec with feed None and its closes (no bk passed) died on None.book before sending, so the
        three 02:00 UTC test shorts stayed open."""
        if self.feed is not None:
            return self.feed.book("mexc", sym)
        _c, tk = self.http("GET", f"{self.B}/api/v1/contract/ticker?symbol={sym}", None, None)
        x = (tk or {}).get("data") or {}
        if isinstance(x, list):
            x = next((r for r in x if r.get("symbol") == sym), {})
        bid, ask = _f(x.get("bid1")), _f(x.get("ask1"))
        return [[(bid, 1e12)], [(ask, 1e12)]] if bid > 0 and ask > 0 else None

    def available(self):
        return _f((self._get("/api/v1/private/account/asset/USDT") or {}).get("availableBalance"))

    def equity(self):
        return _f((self._get("/api/v1/private/account/asset/USDT") or {}).get("equity"))

    def pos_mode(self):
        """1 hedge (MEXC default, Jerome's account on 12-09), 2 one-way."""
        if self._mode is None:
            try:
                m = int(_f(self._get("/api/v1/private/position/position_mode"), 1))
            except LiveError:
                m = 1
            self._mode = m if m in (1, 2) else 1
        return self._mode

    def spec(self, sym):
        """(contractSize, minVol, volUnit, priceUnit, apiAllowed, takerFeeRate) from the public contract detail."""
        if sym not in self._spec:
            _c, d = self.http("GET", f"{self.B}/api/v1/contract/detail?symbol={sym}", None, None)
            x = (d or {}).get("data") or {}
            if isinstance(x, list):
                x = next((r for r in x if r.get("symbol") == sym), {})
            cs = _f(x.get("contractSize"))
            if cs <= 0:
                raise LiveError(f"mexc {sym}: no contract detail")
            self._spec[sym] = (cs, _f(x.get("minVol"), 1) or 1, _f(x.get("volUnit"), 1) or 1,
                               _f(x.get("priceUnit")) or 0.0, x.get("apiAllowed"), _f(x.get("takerFeeRate"), None))
        return self._spec[sym]

    def prepare(self, sym):
        """Contract detail + position mode cached before T (prep). Leverage + isolated ride on every opening order."""
        cs, mn, vu, pu, api, _fee = self.spec(sym)
        if api is False:
            raise LiveError(f"mexc {sym}: contract not open to API orders (apiAllowed false)")
        self.pos_mode()

    def position(self, sym):
        q = 0.0
        cs = self.spec(sym)[0]
        for r in self._get("/api/v1/private/position/open_positions", {"symbol": sym}) or []:
            if r.get("symbol") != sym:
                continue
            q += _f(r.get("holdVol")) * cs * (1 if int(_f(r.get("positionType"))) == 1 else -1)
        return q

    def _round_px(self, px, pu):
        if pu <= 0:
            return float(f"{px:.8g}")
        return round(round(px / pu) * pu, 10)

    def order_body(self, sym, side, vol, reduce=False, stop=None, oid=None, px=0.0, tp=None):
        cs, mn, vu, pu, *_ = self.spec(sym)
        if reduce:     # side = order direction: buy closes a short (2), sell closes a long (4)
            s = 2 if side > 0 else 4
        else:
            s = 1 if side > 0 else 3
        b = {"symbol": sym, "price": self._round_px(px, pu) if px else 0, "vol": vol, "side": s, "type": 5,
             "openType": 1, "externalOid": oid, "positionMode": self.pos_mode()}
        if not reduce:
            b["leverage"] = int(round(self.lev)) or 1
            if stop:
                b["stopLossPrice"] = self._round_px(stop, pu)
                b["lossTrend"] = 2            # fair price: no stop-out on one wick of the last trade
            if tp:
                b["takeProfitPrice"] = self._round_px(tp, pu)
                b["profitTrend"] = 2
        elif self.pos_mode() == 2:
            b["reduceOnly"] = True
        return b

    def _create(self, body):
        with self._olock:          # 4 creates per 2 s
            wait = self._last_order + self.ORDER_GAP_S - self.now()
            if wait > 0:
                self.sleep(wait)
            self._last_order = self.now()
        return self._post("/api/v1/private/order/create", body)

    def _order(self, sym, oid):
        try:
            o = self._get(f"/api/v1/private/order/external/{sym}/{oid}")
        except LiveError:
            return None
        if not o:
            return None
        cs = self.spec(sym)[0]
        out = {"status": int(_f(o.get("state"))), "qty": _f(o.get("dealVol")) * cs, "px": _f(o.get("dealAvgPrice")),
               "fee": abs(_f(o.get("takerFee"))) + abs(_f(o.get("makerFee"))), "id": o.get("orderId"),
               "t_ex": _f(o.get("updateTime")) / 1000 or None}
        if out["qty"] > 0 and out["id"]:
            try:
                deals = self._get(f"/api/v1/private/order/deal_details/{out['id']}") or []
            except LiveError:
                deals = []
            v = sum(_f(x.get("vol")) for x in deals)
            if v > 0:                 # exact fill VWAP + fee from the individual deals
                out["px"] = sum(_f(x.get("price")) * _f(x.get("vol")) for x in deals) / v
                out["qty"] = v * cs
                out["fee"] = sum(abs(_f(x.get("fee"))) for x in deals) or out["fee"]
                ts = [_f(x.get("timestamp")) for x in deals if _f(x.get("timestamp")) > 0]
                if ts:
                    out["t_ex"] = min(ts) / 1000
        return out

    def market(self, sym, side, usd, bk=None, qty=None, reduce=False, link=None, stop=None, tp=None):
        """Market order; usd -> contracts at the book mid unless qty (coins) is given. Fill read back by externalOid."""
        if not reduce:
            self.prepare(sym)
        cs, mn, vu, pu, *_ = self.spec(sym)
        bk = bk or self.book(sym)
        m = mid_of(bk) if bk else 0
        if m <= 0:
            raise LiveError(f"mexc {sym}: no price")
        coins = qty if qty is not None else usd / m
        vol = math.floor(coins / cs / vu + 1e-9) * vu if not reduce else round(coins / cs / vu) * vu
        vol = float(f"{vol:.8g}")
        if vol < mn:
            raise LiveError(f"mexc {sym}: {vol} contracts below the minimum {mn}")
        oid = link or f"dr{int(self.now() * 1000)}{next(_OID) % 1000:03d}{'r' if reduce else 'o'}"
        code, d = self._create(self.order_body(sym, side, vol, reduce=reduce, stop=stop, oid=oid, px=m, tp=tp))
        if not d.get("success") and not self._order(sym, oid):
            raise LiveError(f"mexc {sym}: order/create HTTP {code} {d.get('code')} {d.get('message')}")
        t0, o = self.now(), None
        while True:
            o = self._order(sym, oid)
            if o and o["status"] in (3, 4, 5):
                break
            if self.now() - t0 > 8:
                break
            self.sleep(0.3)        # order queries: 20 per 2 s
        if (not o or o["qty"] <= 0) and not reduce:
            pf = self._pos_fill(sym, side)
            if pf:
                return pf
        if not o or o["qty"] <= 0:
            raise LiveError(f"mexc {sym}: order {oid} not filled ({o})")
        return o

    def _pos_fill(self, sym, side):
        try:
            rows = self._get("/api/v1/private/position/open_positions", {"symbol": sym}) or []
        except LiveError:
            return None
        cs = self.spec(sym)[0]
        want = 1 if side > 0 else 2
        for r in rows:
            if r.get("symbol") == sym and int(_f(r.get("positionType"))) == want and _f(r.get("holdVol")) > 0:
                return {"status": "position", "qty": _f(r.get("holdVol")) * cs, "px": _f(r.get("openAvgPrice")),
                        "fee": 0.0, "id": None}
        return None

    def set_stop(self, sym, side, px, tp=None):
        return None     # attached to the opening order (stopLossPrice / takeProfitPrice)

    def funding_records(self, sym, pages=3):
        out = []
        for p in range(1, pages + 1):
            d = self._get("/api/v1/private/position/funding_records",
                          {"symbol": sym, "page_num": p, "page_size": 100}) or {}
            rows = d.get("resultList") or []
            out += rows
            if len(rows) < 100:
                break
        return out

    @staticmethod
    def signed_funding(r):
        """+ = we received, - = we paid, from the rate and the side (independent of MEXC's sign convention on
        'funding'): shorts receive a positive rate, longs a negative one."""
        amt, rate = abs(_f(r.get("funding"))), _f(r.get("rate"))
        short = int(_f(r.get("positionType"))) == 2
        if rate == 0 or amt == 0:
            return 0.0
        return amt if (rate > 0) == short else -amt

    def funding_between(self, sym, side, t0, t1):
        """Funding MEXC booked on our `side` position of sym with settleTime in [t0, t1] (s) -> (signed USDT, rows).
        Raises on a read error (the caller logs venue_funding None)."""
        want = 1 if side > 0 else 2
        rows = [r for r in self.funding_records(sym)
                if int(_f(r.get("positionType"))) == want and t0 * 1000 <= _f(r.get("settleTime")) <= t1 * 1000]
        return sum(self.signed_funding(r) for r in rows), rows


import base64 as _b64
import datetime as _dt


class GateRead:
    """Gate v4 futures USDT, read-only key check. Sign = HMAC-SHA512 over method, path, query, sha512(body), ts."""
    live = False
    HOST, P = "https://api.gateio.ws", "/api/v4"

    def __init__(self, key, secret, http=http_json, now=time.time):
        self.key, self.secret, self.http, self.now = key, secret, http, now

    def _get(self, path, query=""):
        ts = str(int(self.now()))
        s = "\n".join(["GET", self.P + path, query, hashlib.sha512(b"").hexdigest(), ts])
        sign = hmac.new(self.secret.encode(), s.encode(), hashlib.sha512).hexdigest()
        h = {"KEY": self.key, "Timestamp": ts, "SIGN": sign, "Accept": "application/json", "User-Agent": "mzfq-drift"}
        code, d = self.http("GET", self.HOST + self.P + path + (f"?{query}" if query else ""), h, None)
        if code >= 300 or not isinstance(d, dict):
            raise LiveError(f"gate {path}: HTTP {code} {d.get('label') if isinstance(d, dict) else ''}")
        return d

    def equity(self):
        return _f(self._get("/futures/usdt/accounts").get("total"))

    def account(self):
        d = self._get("/futures/usdt/accounts")
        return {"marginMode": "dual (hedge) - switch to single!" if d.get("in_dual_mode") else "single (one-way) ok",
                "unifiedMarginStatus": "-"}


class OkxRead:
    """OKX v5, read-only key check. Sign = base64(HMAC-SHA256(ts + method + path + body)), ISO ms timestamp."""
    live = False
    B = "https://www.okx.com"

    def __init__(self, key, secret, passphrase, http=http_json, now=time.time):
        self.key, self.secret, self.pp, self.http, self.now = key, secret, passphrase, http, now

    def _get(self, path):
        ts = _dt.datetime.fromtimestamp(self.now(), _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + \
            f"{int(self.now() * 1000) % 1000:03d}Z"
        sign = _b64.b64encode(hmac.new(self.secret.encode(), (ts + "GET" + path).encode(), hashlib.sha256).digest()).decode()
        h = {"OK-ACCESS-KEY": self.key, "OK-ACCESS-SIGN": sign, "OK-ACCESS-TIMESTAMP": ts, "OK-ACCESS-PASSPHRASE": self.pp,
             "Content-Type": "application/json", "User-Agent": "mzfq-drift"}
        code, d = self.http("GET", self.B + path, h, None)
        if str(d.get("code")) != "0":
            raise LiveError(f"okx {path}: HTTP {code} {d.get('code')} {d.get('msg')}")
        return d.get("data") or []

    def equity(self):
        return _f((self._get("/api/v5/account/balance?ccy=USDT") or [{}])[0].get("totalEq"))

    def account(self):
        c = (self._get("/api/v5/account/config") or [{}])[0]
        return {"marginMode": f"posMode {c.get('posMode')} (net_mode = one-way ok)", "unifiedMarginStatus": f"acctLv {c.get('acctLv')}"}


class BitgetRead:
    """Bitget v2 mix, read-only key check. Sign = base64(HMAC-SHA256(ts_ms + method + path?query + body))."""
    live = False
    B = "https://api.bitget.com"

    def __init__(self, key, secret, passphrase, http=http_json, now=time.time):
        self.key, self.secret, self.pp, self.http, self.now = key, secret, passphrase, http, now

    def _get(self, path):
        ts = str(int(self.now() * 1000))
        sign = _b64.b64encode(hmac.new(self.secret.encode(), (ts + "GET" + path).encode(), hashlib.sha256).digest()).decode()
        h = {"ACCESS-KEY": self.key, "ACCESS-SIGN": sign, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": self.pp,
             "Content-Type": "application/json", "locale": "en-US", "User-Agent": "mzfq-drift"}
        code, d = self.http("GET", self.B + path, h, None)
        if str(d.get("code")) != "00000":
            raise LiveError(f"bitget {path}: HTTP {code} {d.get('code')} {d.get('msg')}")
        return d.get("data")

    def equity(self):
        rows = self._get("/api/v2/mix/account/accounts?productType=USDT-FUTURES") or []
        return sum(_f(r.get("usdtEquity") or r.get("accountEquity")) for r in rows)

    def account(self):
        rows = self._get("/api/v2/mix/account/accounts?productType=USDT-FUTURES") or [{}]
        r = rows[0] if rows else {}
        return {"marginMode": f"posMode {r.get('posMode')} (one_way_mode ok)", "unifiedMarginStatus": f"marginMode {r.get('marginMode')}"}


class BitgetExec(BitgetRead):
    """Bitget v2 mix USDT-FUTURES, isolated DRIFT_LEV x. REAL MONEY. Works in one-way mode (side = order direction,
    reduceOnly on closes) and hedge mode (side = position side, tradeSide open/close). The 8% stop rides on the
    opening order as presetStopLossPrice (Bitget attaches it to the position; closing the position cancels it), and
    the trader also watches the book mid. Keys BITGET_DRIFT_KEY / _SECRET / _PASSPHRASE (trade permission, IP-locked).
    12-09 Jerome: first live capital ($1,000) goes to the 15 min fade book on Bitget."""
    live = True
    preset_stop = True
    PT, MC = "USDT-FUTURES", "USDT"

    def __init__(self, key, secret, passphrase, feed, lev, http=http_keep, now=time.time, sleep=time.sleep):
        super().__init__(key, secret, passphrase, http=http, now=now)
        self.feed, self.lev, self.sleep, self.v = feed, lev, sleep, "bitget"
        self._spec, self._ready, self._pos_mode = {}, set(), None

    def _send(self, method, path, params=None):
        """Signed request -> raw (http code, reply). GET params go in the query (signed as path?query)."""
        ts = str(int(self.now() * 1000))
        body = None
        if method == "GET":
            qs = urllib.parse.urlencode(params or {})
            path = path + (f"?{qs}" if qs else "")
            pre = ts + "GET" + path
        else:
            body = json.dumps(params or {}, separators=(",", ":"))
            pre = ts + method + path + body
        sign = _b64.b64encode(hmac.new(self.secret.encode(), pre.encode(), hashlib.sha256).digest()).decode()
        h = {"ACCESS-KEY": self.key, "ACCESS-SIGN": sign, "ACCESS-TIMESTAMP": ts, "ACCESS-PASSPHRASE": self.pp,
             "Content-Type": "application/json", "locale": "en-US", "User-Agent": "mzfq-drift"}
        return self.http(method, self.B + path, h, body)

    def _req(self, method, path, params=None):
        code, d = self._send(method, path, params)
        if str(d.get("code")) != "00000":
            raise LiveError(f"bitget {path}: HTTP {code} {d.get('code')} {d.get('msg')}")
        return d.get("data")

    def book(self, sym):
        return self.feed.book("bitget", sym)

    def available(self):
        rows = self._req("GET", "/api/v2/mix/account/accounts", {"productType": self.PT}) or []
        return sum(_f(r.get("available")) for r in rows)

    def pos_mode(self, sym="BTCUSDT"):
        """one_way_mode / hedge_mode. The accounts list leaves posMode null on an empty account (12-09 probe: Bitget's
        default is HEDGE and a one-way order failed 40774), so fall back to the single-account read, then hedge."""
        if self._pos_mode is None:
            rows = self._req("GET", "/api/v2/mix/account/accounts", {"productType": self.PT}) or [{}]
            m = (rows[0] if rows else {}).get("posMode")
            if not m:
                code, d = self._send("GET", "/api/v2/mix/account/account",
                                     {"symbol": sym, "productType": self.PT, "marginCoin": self.MC})
                m = ((d or {}).get("data") or {}).get("posMode") if str((d or {}).get("code")) == "00000" else None
            self._pos_mode = m or "hedge_mode"
        return self._pos_mode

    MODE_ERR = ("40774",)    # 'order type for unilateral position must also be the unilateral position type'

    def _place(self, build):
        """place-order; on a position-mode mismatch flip the cached mode, rebuild and retry once."""
        b = build()
        code, d = self._send("POST", "/api/v2/mix/order/place-order", b)
        if str(d.get("code")) in self.MODE_ERR:
            self._pos_mode = "one_way_mode" if self.pos_mode() == "hedge_mode" else "hedge_mode"
            b = build()
            code, d = self._send("POST", "/api/v2/mix/order/place-order", b)
        return b, code, d

    def spec(self, sym):
        """(qty step, min qty, min USDT, price step) from the contract config."""
        if sym not in self._spec:
            rows = self._req("GET", "/api/v2/mix/market/contracts", {"productType": self.PT, "symbol": sym}) or []
            c = rows[0] if rows else {}
            vp, pp = int(_f(c.get("volumePlace"), 0)), int(_f(c.get("pricePlace"), 4))
            step = _f(c.get("sizeMultiplier")) or 10 ** -vp
            pstep = (_f(c.get("priceEndStep"), 1) or 1) * 10 ** -pp
            self._spec[sym] = (step, _f(c.get("minTradeNum")), _f(c.get("minTradeUSDT"), 5.0), pstep, vp, pp)
        return self._spec[sym]

    def prepare(self, sym):
        """Isolated margin + leverage, once per symbol (Bitget refuses a margin-mode change with a position open:
        `position` is checked first by the trader, so a refusal here means something is open)."""
        if sym in self._ready:
            return
        base = {"symbol": sym, "productType": self.PT, "marginCoin": self.MC}
        code, d = self._send("POST", "/api/v2/mix/account/set-margin-mode", {**base, "marginMode": "isolated"})
        if str(d.get("code")) != "00000":
            acct = self._req("GET", "/api/v2/mix/account/account", {**base}) or {}
            if acct.get("marginMode") != "isolated":
                raise LiveError(f"bitget {sym}: margin mode not isolated ({d.get('code')} {d.get('msg')})")
        L = f"{self.lev:g}"
        code, d = self._send("POST", "/api/v2/mix/account/set-leverage", {**base, "leverage": L})
        if str(d.get("code")) != "00000":      # isolated: some accounts want it per side
            for hs in ("long", "short"):
                self._req("POST", "/api/v2/mix/account/set-leverage", {**base, "leverage": L, "holdSide": hs})
        self._ready.add(sym)

    def position(self, sym):
        rows = self._req("GET", "/api/v2/mix/position/single-position",
                         {"symbol": sym, "productType": self.PT, "marginCoin": self.MC}) or []
        q = 0.0
        for r in rows:
            q += _f(r.get("total")) * (1 if r.get("holdSide") == "long" else -1 if r.get("holdSide") == "short" else 0)
        return q

    def _order(self, sym, coid):
        code, d = self._send("GET", "/api/v2/mix/order/detail", {"symbol": sym, "productType": self.PT, "clientOid": coid})
        if str(d.get("code")) != "00000" or not d.get("data"):
            return None
        o = d["data"]
        out = {"status": o.get("state"), "qty": _f(o.get("baseVolume")), "px": _f(o.get("priceAvg")),
               "fee": abs(_f(o.get("fee"))), "id": o.get("orderId")}
        if out["status"] == "filled" and out["id"]:
            fx = self.fills_vwap(sym, out["id"])
            if fx:                       # 12-17: exact fill VWAP (priceAvg is rounded to the contract's price places)
                out["px_avg"] = out["px"]
                out["px"], out["qty"] = fx["px"], fx["qty"]
                out["fee"] = fx["fee"] or out["fee"]
        return out

    def fills_vwap(self, sym, order_id):
        """12-17 (Jerome: live Bitget P&L ~0.5-0.7 USD/trade off Bitget's position history): VWAP, qty and fee of an
        order from its individual fills (/order/fills). None when the fills can't be read (caller keeps priceAvg)."""
        try:
            code, d = self._send("GET", "/api/v2/mix/order/fills",
                                 {"symbol": sym, "productType": self.PT, "orderId": order_id})
        except Exception:  # noqa: BLE001
            return None
        if str(d.get("code")) != "00000":
            return None
        fl = (d.get("data") or {}).get("fillList") or []
        q = sum(_f(x.get("baseVolume")) for x in fl)
        if q <= 0:
            return None
        quote = sum(_f(x.get("quoteVolume")) or _f(x.get("price")) * _f(x.get("baseVolume")) for x in fl)
        fee = sum(abs(_f(fd.get("totalFee"))) for x in fl for fd in (x.get("feeDetail") or []))
        return {"px": quote / q, "qty": q, "fee": fee, "n": len(fl)}

    @staticmethod
    def _fmt(x, places):
        return f"{x:.{max(places, 0)}f}"

    def order_body(self, sym, side, qty, reduce=False, stop=None, coid=None, limit=None, post_only=False, tp=None):
        step, mn, mnot, pstep, vp, pp = self.spec(sym)
        b = {"symbol": sym, "productType": self.PT, "marginMode": "isolated", "marginCoin": self.MC,
             "size": self._fmt(qty, vp), "orderType": "limit" if limit else "market", "clientOid": coid}
        if limit:
            b["price"] = self._fmt(math.floor(limit / pstep) * pstep, pp)
            b["force"] = "post_only" if post_only else "gtc"
        if self.pos_mode() == "hedge_mode":
            # hedge: side = the POSITION side; closing a long is side=buy + tradeSide=close
            pos_side = -side if reduce else side
            b["side"] = "buy" if pos_side > 0 else "sell"
            b["tradeSide"] = "close" if reduce else "open"
        else:
            b["side"] = "buy" if side > 0 else "sell"
            if reduce:
                b["reduceOnly"] = "YES"
        if stop and not reduce:
            b["presetStopLossPrice"] = self._fmt(round(stop / pstep) * pstep, pp)
        if tp and not reduce:                    # 12-14: take profit rides on the opening order too
            b["presetStopSurplusPrice"] = self._fmt(round(tp / pstep) * pstep, pp)
        return b

    def market(self, sym, side, usd, bk=None, qty=None, reduce=False, link=None, stop=None, tp=None):
        """Market order; usd -> qty at the book mid unless qty is given. Fill read back by clientOid."""
        if not reduce:
            self.prepare(sym)
        step, mn, mnot, *_ = self.spec(sym)
        bk = bk or self.book(sym)
        m = mid_of(bk) if bk else 0
        if qty is None:
            if m <= 0:
                raise LiveError(f"bitget {sym}: no price")
            qty = math.floor(usd / m / step + 1e-9) * step if step else usd / m
        if qty < mn or (not reduce and qty * (m or 1) < mnot):
            raise LiveError(f"bitget {sym}: qty {qty} below minimum ({mn}, ${mnot})")
        coid = link or f"dr{int(self.now() * 1000)}{next(_OID) % 1000:03d}{'r' if reduce else 'o'}"   # unique when sent at once
        _, code, d = self._place(lambda: self.order_body(sym, side, qty, reduce=reduce, stop=stop, coid=coid, tp=tp))
        if str(d.get("code")) != "00000" and not self._order(sym, coid):
            raise LiveError(f"bitget {sym}: place-order HTTP {code} {d.get('code')} {d.get('msg')}")
        t0, o = self.now(), None
        while True:
            o = self._order(sym, coid)
            if o and o["status"] in ("filled", "canceled", "cancelled"):
                break
            if self.now() - t0 > 8:
                break
            self.sleep(0.25)     # orders sent at once share the 10/s order-detail limit
        if (not o or o["qty"] <= 0) and not reduce:
            # detail never confirmed (rate limit / slow): if the position is there, book it from the position so a
            # real open position is never left unbooked (it would miss its timed close)
            pf = self._pos_fill(sym, side)
            if pf:
                return pf
        if not o or o["qty"] <= 0:
            raise LiveError(f"bitget {sym}: order {coid} not filled ({o})")
        return o

    def _pos_fill(self, sym, side):
        try:
            rows = self._req("GET", "/api/v2/mix/position/single-position",
                             {"symbol": sym, "productType": self.PT, "marginCoin": self.MC}) or []
        except LiveError:
            return None
        want = "long" if side > 0 else "short"
        for r in rows:
            if r.get("holdSide") == want and _f(r.get("total")) > 0:
                return {"status": "position", "qty": _f(r.get("total")), "px": _f(r.get("openPriceAvg")),
                        "fee": 0.0, "id": None}
        return None

    def set_stop(self, sym, side, px, tp=None):
        return None     # attached to the opening order (presetStopLossPrice / presetStopSurplusPrice)

    def probe_order(self, sym="DOGEUSDT", far=0.5):
        """Order-permission probe (12-09, like mexc-probe): ONE post-only limit BUY of the minimum size at `far` x the
        last price (50% under market: cannot fill), cancelled at once. Does not change margin mode or leverage.
        Returns (step, result) lines; ends with the open-order count for the symbol (must be 0)."""
        out = []
        try:
            rows = self._req("GET", "/api/v2/mix/account/accounts", {"productType": self.PT}) or [{}]
            r = rows[0] if rows else {}
            out.append(("account", {k: r.get(k) for k in ("marginCoin", "usdtEquity", "available", "posMode",
                                                           "marginMode", "crossedMarginLeverage")}))
        except LiveError as e:
            out.append(("account", str(e)))
            return out
        step, mn, mnot, pstep, vp, pp = self.spec(sym)
        code, tk = self.http("GET", f"{self.B}/api/v2/mix/market/ticker?symbol={sym}&productType={self.PT}", None, None)
        last = _f((((tk or {}).get("data") or [{}])[0]).get("lastPr"))
        if not last:
            out.append(("abort", f"no last price (HTTP {code})"))
            return out
        px = last * far
        qty = max(mn, math.ceil(mnot * 1.05 / px / step) * step)     # min size that clears the min USDT at that price
        coid = f"mzfqprobe{int(self.now())}"
        self.pos_mode(sym)
        out.append(("position mode", self._pos_mode))
        b, code, r = self._place(lambda: self.order_body(sym, 1, qty, coid=coid, limit=px, post_only=True))
        out.append(("order", {"last": last, **b}))
        out.append(("order reply", {"http": code, "code": r.get("code"), "msg": r.get("msg"), "data": r.get("data"),
                                    "mode used": self._pos_mode}))
        if str(r.get("code")) == "00000":
            code, c = self._send("POST", "/api/v2/mix/order/cancel-order",
                                 {"symbol": sym, "productType": self.PT, "marginCoin": self.MC, "clientOid": coid})
            out.append(("cancel reply", {"http": code, "code": c.get("code"), "msg": c.get("msg")}))
        code, p = self._send("GET", "/api/v2/mix/order/orders-pending", {"symbol": sym, "productType": self.PT})
        lst = ((p or {}).get("data") or {}).get("entrustedList") or []
        out.append(("open orders now", {"http": code, "code": p.get("code"), "count": len(lst)}))
        return out


class HlRead:
    """Hyperliquid: public account read by address (no key needed to read). HL_DRIFT_ADDRESS = the MAIN account
    address the API wallet trades for (not the API wallet's own address)."""
    live = False

    def __init__(self, address, http=http_json):
        self.addr, self.http = address, http

    def _state(self):
        code, d = self.http("POST", "https://api.hyperliquid.xyz/info", {"Content-Type": "application/json",
                                                                         "User-Agent": "mzfq-drift"},
                            json.dumps({"type": "clearinghouseState", "user": self.addr}))
        if code != 200 or "marginSummary" not in d:
            raise LiveError(f"hl clearinghouseState: HTTP {code}")
        return d

    def equity(self):
        return _f(self._state()["marginSummary"].get("accountValue"))

    def account(self):
        return {"marginMode": "n/a", "unifiedMarginStatus": f"{len(self._state().get('assetPositions') or [])} positions"}


def read_execs(env):
    """Signed read-only clients for `check` (venues whose keys are in env but have no live executor yet)."""
    out = {}
    if env.get("MEXC_DRIFT_KEY") and env.get("MEXC_DRIFT_SECRET"):
        out["mexc"] = MexcRead(env["MEXC_DRIFT_KEY"], env["MEXC_DRIFT_SECRET"])
    if env.get("GATE_DRIFT_KEY") and env.get("GATE_DRIFT_SECRET"):
        out["gate"] = GateRead(env["GATE_DRIFT_KEY"], env["GATE_DRIFT_SECRET"])
    if env.get("OKX_DRIFT_KEY") and env.get("OKX_DRIFT_SECRET") and env.get("OKX_DRIFT_PASSPHRASE"):
        out["okx"] = OkxRead(env["OKX_DRIFT_KEY"], env["OKX_DRIFT_SECRET"], env["OKX_DRIFT_PASSPHRASE"])
    if env.get("BITGET_DRIFT_KEY") and env.get("BITGET_DRIFT_SECRET") and env.get("BITGET_DRIFT_PASSPHRASE"):
        out["bitget"] = BitgetRead(env["BITGET_DRIFT_KEY"], env["BITGET_DRIFT_SECRET"], env["BITGET_DRIFT_PASSPHRASE"])
    if env.get("HL_DRIFT_ADDRESS"):
        out["hl"] = HlRead(env["HL_DRIFT_ADDRESS"])
    return out


def live_execs(env, feed, lev):
    out = {}
    if env.get("BYBIT_DRIFT_KEY") and env.get("BYBIT_DRIFT_SECRET"):
        out["bybit"] = BybitExec(env["BYBIT_DRIFT_KEY"], env["BYBIT_DRIFT_SECRET"], feed, lev)
    if env.get("BITGET_DRIFT_KEY") and env.get("BITGET_DRIFT_SECRET") and env.get("BITGET_DRIFT_PASSPHRASE"):
        out["bitget"] = BitgetExec(env["BITGET_DRIFT_KEY"], env["BITGET_DRIFT_SECRET"], env["BITGET_DRIFT_PASSPHRASE"],
                                   feed, lev)
    if env.get("MEXC_DRIFT_KEY") and env.get("MEXC_DRIFT_SECRET"):
        out["mexc"] = MexcExec(env["MEXC_DRIFT_KEY"], env["MEXC_DRIFT_SECRET"], feed, lev)
    return out


# ---------------------------------------------------------------- state + log
# ---------------------------------------------------------------- paid funding (12-09, Jerome: book the ACTUAL rate)
FUND_WAIT_S = 150           # first look for the paid rate this long after T (venues publish it within ~1-2 min)
FUND_RETRY_S = 300
FUND_TRIES = 6              # then give up: row with f_paid null, paper funding stays at the predicted rate


def paid_rate(feed, v, sym, T):
    """The funding rate the venue actually settled at T (its funding history), or None."""
    A = fundxv.ADAPT[v]()
    if v == "gate":
        A.qm = getattr(feed, "mult", {}).get("gate", {})
    paid = None
    for t, f in A.funding(sym, T - 3600):
        if abs(t - T) <= 120:
            paid = f
    return paid


def fund_due(rows, now, wait=FUND_WAIT_S):
    """BOTH trades whose run leg went through T (a flip row) and that have no 'fund' row yet, T + wait passed.
    -> [{id, v, sym, T, side, f_pred, notional, booked}] (side = run-leg side; booked = paper funding already booked)."""
    enters = {r.get("id"): r for r in rows if r.get("k") == "enter" and r.get("leg") == "run"}
    done = {r.get("id") for r in rows if r.get("k") == "fund"}
    out = []
    for r in rows:
        if r.get("k") != "flip" or r.get("id") in done:
            continue
        e = enters.get(r.get("id"))
        if not e or now < e["T"] + wait or e.get("mode") == "LIVE":
            continue
        out.append({"id": r["id"], "v": e["v"], "sym": e["sym"], "T": e["T"], "side": e["side"], "f_pred": e["f"],
                    "notional": e["qty"] * r["px"], "booked": r.get("funding") or 0.0,
                    "missed": bool(r.get("funding_missed"))})
    return out


def with_paid(rows):
    """Close rows with the paid-funding correction applied (funding / net / ret_pct = paid; funding_pred kept)."""
    fund = {r.get("id"): r for r in rows if r.get("k") == "fund"}
    out = []
    for r in rows:
        if r.get("k") != "close":
            continue
        fr = fund.get(r.get("id"))
        if fr:
            r = dict(r)
            adj = fr.get("adj") or 0.0
            r["funding_pred"] = r.get("funding")
            r["funding"] = (r.get("funding") or 0.0) + adj
            r["net"] = (r.get("net") or 0.0) + adj
            if r.get("usd"):
                r["ret_pct"] = r["net"] / r["usd"] * 100
            r["f_paid"], r["f_pred"] = fr.get("f_paid"), fr.get("f_pred")
        out.append(r)
    return out


class Book:
    def __init__(self, d, cfg, now=time.time):
        self.dir, self.cfg, self.now = d, cfg, now
        os.makedirs(d, exist_ok=True)
        self.lock = threading.RLock()
        self.path = os.path.join(d, "state.json")
        self.log_path = os.path.join(d, "trades.jsonl")
        st = {}
        if os.path.exists(self.path):
            try:
                st = json.load(open(self.path))
            except ValueError:
                st = {}
        self.eq = st.get("eq") or {v: cfg.start_eq for v in VENUES}      # paper equity per venue
        self.open = st.get("open") or {}                                  # key v|sym -> position dict
        self.day = st.get("day") or {"d": "", "start": 0.0, "pnl": 0.0}
        self.live_pnl = st.get("live_pnl") or {}                          # realised LIVE net per venue (DRIFT_ALLOC)
        # 12-10: trades.jsonl is the ledger (fixclose.py corrects close rows there): rebuild realised LIVE net per venue
        # and today's day P&L from the close rows on every start, so a corrected row reaches the halt and status
        lp, dp = ledger(load(d), self.day.get("d"))
        if lp or self.live_pnl:
            self.live_pnl = lp
        if self.day.get("d"):
            self.day["pnl"] = dp
        # 12-12 (Jerome: day start 1350.83 vs real equity $1,197): a day_reset row written today also re-bases the
        # day's start equity: to the row's 'start' if given (reset-day --start X), else 0 = re-read from the venues at
        # the next entry check (roll_day). Applied once per reset row (reset_t), so a later restart keeps it.
        today = time.strftime("%Y-%m-%d", time.gmtime(self.now()))
        rr = [r for r in load(d) if r.get("k") == "day_reset"
              and time.strftime("%Y-%m-%d", time.gmtime(r.get("t", 0))) == today]
        if rr:
            last = max(rr, key=lambda r: r.get("t", 0))
            if last.get("t", 0) > (self.day.get("reset_t") or 0):
                if self.day.get("d") != today:
                    self.day = {"d": today, "start": 0.0, "pnl": ledger(load(d), today)[1]}
                self.day["start"] = float(last.get("start") or 0.0)
                self.day["reset_t"] = last.get("t", 0)
                self.save()

    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            json.dump({"eq": self.eq, "open": self.open, "day": self.day, "live_pnl": self.live_pnl}, open(tmp, "w"))
            os.replace(tmp, self.path)

    def log(self, rec):
        rec = {"t": round(self.now(), 3), **rec}
        with self.lock, open(self.log_path, "a") as fh:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        try:      # 12-10: a closed/broken stdout must never stop the trade path (the row is already in trades.jsonl)
            print(json.dumps(rec, separators=(",", ":")), flush=True)
        except Exception:  # noqa: BLE001
            pass

    def killed(self):
        return os.path.exists(os.path.join(self.dir, "KILL"))

    def roll_day(self, total_eq):
        d = time.strftime("%Y-%m-%d", time.gmtime(self.now()))
        with self.lock:
            if self.day.get("d") != d:
                self.day = {"d": d, "start": total_eq, "pnl": 0.0}
            elif not (self.day.get("start") or 0) > 0 and total_eq > 0:   # 12-12: re-based by reset-day
                self.day["start"] = total_eq

    def day_halted(self):
        st = self.day.get("start") or 0
        return st > 0 and self.day.get("pnl", 0) < -self.cfg.day_loss_pct / 100 * st

    def margin_used(self, v):
        return sum(p["usd"] / self.cfg.lev for p in self.open.values() if p["v"] == v)


# ---------------------------------------------------------------- engine
class Trader:
    def __init__(self, cfg, d, feed=None, execs=None, env=os.environ, now=time.time):
        self.cfg, self.now = cfg, now
        self.feed = feed or fundlive.Feed()
        self.book = Book(d, cfg, now)
        self.live = execs if execs is not None else (live_execs(env, self.feed, cfg.lev) if cfg.real else {})
        self.events = {}
        # settlements already traded (closed) in this book: never entered again, also after a stop or a restart
        # (12-09: a Bybit ZETA run leg was stopped 12 min before T and the same settlement was entered again)
        self.done = {r["id"] for r in load(d) if r.get("k") == "close" and r.get("id")}
        self.heap, self.hlock, self.seq = [], threading.Lock(), itertools.count()
        self.pool = ThreadPoolExecutor(max_workers=16)
        # 12-10 (Jerome: two live shorts not closed at T+15m): flips/closes run on their own workers so they can
        # never queue behind book reads (stop checks, watch list, preps)
        self.exit_pool = ThreadPoolExecutor(max_workers=8)
        self._stopping, self._overdue = threading.Lock(), {}
        self.fire_pool = ThreadPoolExecutor(max_workers=FIRE_MAX)   # concurrent entry orders + their pre-reads
        self._idl, self._idl_lock = {}, threading.Lock()
        self.ahead = {}          # venue -> [(sym, f, T)] next settlements with |f| >= WATCH_NEAR x the bar (watch list)
        self._depth, self._watching = {}, threading.Lock()
        self._prepped, self._vmargin = {}, {}     # 12-10 pre-T reads: eid -> (t, (book, why)); venue -> (t, eq, avail)

    def _lk(self, eid):
        """One lock per trade id: enter / flip / close / stop for the same trade never run at once (12-09: a raced
        double flip booked the funding twice and two closes logged the same trade twice)."""
        with self._idl_lock:
            return self._idl.setdefault(eid, threading.RLock())

    def enter(self, eid):
        with self._lk(eid):
            e = self.events.get(eid)
            if not e or e.get("entered") or eid in self.done:
                return
            e["entered"] = True
            self._enter(eid)

    def flip(self, eid):
        with self._lk(eid):
            self._flip(eid)

    def close(self, eid, why="exit"):
        with self._lk(eid):
            self._close(eid, why)

    def mode(self):
        return "LIVE" if self.cfg.real else "DRY"

    def ex(self, v):
        """Executor for venue v, or None (live mode without a live executor: the venue is skipped)."""
        if self.cfg.real:
            return self.live.get(v)
        return PaperExec(v, self.feed, self.book.eq.get(v, self.cfg.start_eq))

    def equity(self, v, ex):
        try:
            eq = ex.equity()
        except Exception as e:  # noqa: BLE001
            self.book.log({"k": "warn", "v": v, "msg": f"equity read failed: {e}"[:200]})
            return 0.0
        if self.cfg.real and v in self.cfg.alloc:   # shared account: only this book's slice
            eq = min(eq, self.cfg.alloc[v] + self.book.live_pnl.get(v, 0.0))
        return max(eq, 0.0)

    # -- scheduling
    def push(self, at, eid, what):
        with self.hlock:
            heapq.heappush(self.heap, (at, next(self.seq), eid, what))

    def consider(self, v, sym, f, T):
        eid = f"{v}|{sym}|{T}"
        lead = T - self.now()
        if eid in self.done:
            return
        if eid in self.events:
            self.events[eid]["f"] = f
            return
        if lead < self.cfg.min_lead_s or lead > self.cfg.lead_s + self.cfg.every * 2:
            return
        if self.cfg.mode == "fade" and self.cfg.side != "both":
            if (self.cfg.open_side(f) == -1) != (self.cfg.side == "short"):   # fade or follow (DRIFT_DIR)
                return
        self.events[eid] = {"v": v, "sym": sym, "T": T, "f": f}
        at = T + self.cfg.flip_s if self.cfg.mode == "fade" else max(T - self.cfg.lead_s, self.now())
        if self.cfg.real and self.cfg.mode == "fade" and at - PREP_S > self.now():
            self.push(at - PREP_S, eid, "prep")     # 12-10: every read done before T, only the order at T+1 s
        self.push(at, eid, "enter")

    def prep(self, eid):
        """12-10 (Jerome: first Bybit fills landed ~4 s after T): at T+1s-PREP_S do every read the entry needs
        (outside-position check, order book, margin mode + leverage, lot/tick, equity + free margin) so that at
        T+1 s the batch only sends the orders. Also warms the kept-alive connections. Cached reads count for
        PREP_MAX_AGE_S; a missing or failed prep just means the entry does the reads itself, as before."""
        e = self.events.get(eid)
        if not e or e.get("entered"):
            return
        v, sym = e["v"], e["sym"]
        ex = self.ex(v)
        if ex is None:
            return
        t0 = self.now()
        try:
            res = self._read_entry(ex, sym)
            if hasattr(ex, "tick"):
                ex.tick(sym)
            if hasattr(ex, "lot"):
                ex.lot(sym)
        except Exception as e2:  # noqa: BLE001
            res = (None, f"prep: {e2}"[:120])
        with self._idl_lock:
            self._prepped[eid] = (self.now(), res)
        for x in self.cfg.venues:            # day-halt total reads every venue's equity: cache them all
            if self.ex(x) is not None:
                self._venue_margin(x, self.ex(x), max_age=5.0)
        self.book.log({"k": "prep", "id": eid, "v": v, "sym": sym, "ms": round((self.now() - t0) * 1000),
                       "ok": res[1] is None, "why": res[1]})

    def _read_entry(self, ex, sym):
        """Outside position + book + margin/leverage setup for one entry -> (book, None) or (None, why)."""
        if self.cfg.real and hasattr(ex, "position"):
            # one-way mode nets positions per contract, and setting leverage would change it for everyone: never
            # trade a contract where the account already holds a position this book didn't open
            try:
                if abs(ex.position(sym)) > 0:
                    return None, "outside position on this contract (another book's?)"
            except Exception as e:  # noqa: BLE001
                return None, f"position read failed: {e}"[:120]
        bk = ex.book(sym)
        if not bk:
            return None, "no book"
        if self.cfg.real and hasattr(ex, "prepare"):    # margin mode + leverage now, not on the order path
            try:
                ex.prepare(sym)
            except Exception as e:  # noqa: BLE001
                return None, f"margin/leverage setup failed: {e}"[:160]
        return bk, None

    def _venue_margin(self, v, ex, max_age=PREP_MAX_AGE_S):
        """(equity, exchange free margin or None), cached per venue for max_age s."""
        with self._idl_lock:
            c = self._vmargin.get(v)
        if c and self.now() - c[0] <= max_age:
            return c[1], c[2]
        eq = self.equity(v, ex)
        avail = None
        if self.cfg.real and hasattr(ex, "available"):
            try:
                avail = ex.available()
            except Exception as e2:  # noqa: BLE001
                self.book.log({"k": "warn", "v": v, "msg": f"available read failed: {e2}"[:200]})
        with self._idl_lock:
            self._vmargin[v] = (self.now(), eq, avail)
        return eq, avail

    def refresher(self, v, stop_evt):
        # read a lower bar (WATCH_NEAR x) so the watch list also shows coins just under it; trade only the real bar
        vt = ",".join(f"{k.split('=')[0]}={float(k.split('=')[1]) * WATCH_NEAR:g}"
                      for k in (self.cfg.venue_thr or "").split(",") if "=" in k)
        low = min(self.cfg.thr, self.cfg.hourly_thr) if self.cfg.hourly_thr > 0 else self.cfg.thr
        a = argparse.Namespace(min_turn=self.cfg.min_turn, thr=low * WATCH_NEAR, venue_thr=vt)
        while not stop_evt.is_set():
            t0 = self.now()
            try:
                rows = self.feed.candidates(v, a)
                miss = (getattr(self.feed, "next_miss", None) or {}).pop(v, None)
                if miss:        # next settlement time unreadable after retries: coin not tradable this round
                    self.book.log({"k": "warn", "v": v, "msg": f"no next funding time for {len(miss)} coin(s): "
                                                             f"{','.join(miss[:8])}"[:200]})
                self.ahead[v] = [(sym, f, T) for sym, f, T, _tv in rows if 0 < T - t0 <= WATCH_AHEAD_S]
                for sym, f, T, _tv in rows:
                    if abs(f) * 100 >= self.cfg.base_bar(v, sym, f) + fee_extra_bar(v, sym):
                        self.consider(v, sym, f, T)
            except Exception as e:  # noqa: BLE001
                self.book.log({"k": "warn", "v": v, "msg": f"refresh: {e}"[:200]})
            stop_evt.wait(max(5.0, self.cfg.every - (self.now() - t0)))

    # -- actions
    def dispatch(self, due):
        """Submit due actions. Entries due together on one venue run in ONE task, biggest |f| first (12-09, Jerome:
        when margin runs short the strongest signals get the full size and the weakest is the one shrunk/skipped)."""
        enters = {}
        for _, _, eid, what in due:
            e = self.events.get(eid) if what == "enter" else None
            if e:
                enters.setdefault(e["v"], []).append(eid)
            else:
                self.submit(self.exit_pool if what in ("close", "flip") else self.pool, getattr(self, what), eid)
        for v, ids in enters.items():
            # fade side is against the funding sign: f < 0 -> short. Jerome 12-09: shorts first (biggest |f|), then longs
            fs = {i: (self.events.get(i) or {}).get("f") or 0.0 for i in ids}
            ids.sort(key=lambda i: (fs[i] > 0, -abs(fs[i])))
            self.submit(self.pool, self._enter_many, ids)

    def submit(self, pool, fn, *a):
        """pool.submit, but an exception inside the task is logged (it used to vanish with the future)."""
        def done(fu):
            ex = fu.exception()
            if ex is not None:
                try:
                    self.book.log({"k": "error", "step": "task", "msg": f"{getattr(fn, '__name__', fn)}{a}: {ex!r}"[:300]})
                except Exception:  # noqa: BLE001
                    pass
        fu = pool.submit(fn, *a)
        fu.add_done_callback(done)
        return fu

    def overdue(self):
        """12-10 watchdog: every open position past its flip/close time + EXIT_GRACE_S gets the action queued again
        (whatever lost it: an exception before the close was queued, a stuck worker, a restart race). Closes are
        idempotent under the per-trade lock: a second one finds the position gone and does nothing."""
        now = self.now()
        for pos in list(self.book.open.values()):
            fade = pos.get("leg") == "fade"
            due = pos["T"] + (self.cfg.exit_s if fade else self.cfg.flip_s)
            eid = pos["id"]
            if now < due + EXIT_GRACE_S or now - self._overdue.get(eid, 0) < EXIT_RETRY_S:
                continue
            self._overdue[eid] = now
            if eid not in self.events:
                self.events[eid] = {"v": pos["v"], "sym": pos["sym"], "T": pos["T"], "f": pos["f"], "entered": True}
            what = "close" if fade or now >= pos["T"] + self.cfg.exit_s else "flip"
            self.book.log({"k": "warn", "id": eid, "msg": f"overdue {what}: {now - due:.0f} s past due, re-queued"})
            self.submit(self.exit_pool, getattr(self, what), eid)

    def _enter_many(self, ids):
        """All entries due together on one venue (12-09, Jerome: 'all at once so we don't miss a move'): claim them,
        size every one up front from ONE free-margin read in priority order (the tail shrinks or is skipped), then
        send the orders concurrently. Waits for the fills before releasing the venue (next batch sees the margin)."""
        ids = [i for i in ids if i in self.events]
        if not ids:
            return
        v = self.events[ids[0]]["v"]
        try:
            with self._vlock(v):
                claimed = []
                for eid in ids:
                    with self._lk(eid):
                        e = self.events.get(eid)
                        if not e or e.get("entered") or eid in self.done:
                            continue
                        e["entered"] = True
                        claimed.append(eid)
                plans = self._plan(v, claimed)
                if len(plans) == 1:
                    self._fire_safe(plans[0])
                elif plans:
                    futs = [self.fire_pool.submit(self._fire_safe, p) for p in plans]
                    for fu in futs:
                        fu.result()
        except Exception as ex:      # noqa: BLE001  (never kill the worker; the run loop keeps going)
            self.book.log({"k": "warn", "v": v, "msg": f"enter batch: {ex}"[:200]})

    def _vlock(self, v):
        with self._idl_lock:
            return self._idl.setdefault("venue:" + v, threading.RLock())

    def _slot_skip(self, eid, v, T, planned=0):
        """DRIFT_MAX_OPEN: None if this event may take a slot on venue v, else the skip reason. Rank by |f| among the
        events settling at the same T on v that haven't traded yet (this one included); `planned` = slots already
        given to earlier entries of the same batch."""
        cap = self.cfg.max_open
        if cap <= 0:
            return None
        used = sum(1 for p in self.book.open.values() if p["v"] == v) + planned
        free = cap - used
        if free <= 0:
            return f"max open ({used}/{cap} on {v})"
        mine = abs(self.events[eid]["f"])
        rivals = [x for k, x in self.events.items() if k != eid and x["v"] == v and x["T"] == T
                  and not x.get("entered") and k not in self.done and abs(x["f"]) > mine]
        if len(rivals) >= free:
            return f"max open: {len(rivals)} bigger |f| at this settlement for {free} free slot(s) on {v}"
        return None

    def _enter(self, eid):
        e = self.events.get(eid)
        if not e:
            return
        with self._vlock(e["v"]):     # one entry batch at a time per venue (slot cap + margin read stay consistent)
            self._enter_locked(eid)

    def _enter_locked(self, eid):
        for p in self._plan(self.events[eid]["v"], [eid]) if eid in self.events else []:
            self._fire_safe(p)

    def _plan(self, v, ids):
        """Checks + sizes for entries on venue v, in the given (priority) order -> plans ready to send. Skips are
        logged and dropped. Exchange reads (position, book, margin/leverage setup) run concurrently; sizing runs in
        order on one free-margin figure, each planned trade taking its margin (n / lev / MARGIN_USE) off it."""
        ex = self.ex(v)
        fade = self.cfg.mode == "fade"
        skips, todo = [], []

        def skip(eid, why):
            skips.append((eid, why))

        common = None
        if self.book.killed():
            common = "kill switch"
        elif ex is None:
            common = "no live executor/keys for venue"
        for eid in ids:
            e = self.events.get(eid)
            if not e:
                continue
            key = f"{v}|{e['sym']}"
            if common:
                skip(eid, common)
            elif key in self.book.open:
                skip(eid, "already open")
            elif abs(e["f"]) * 100 < self.cfg.base_bar(v, e["sym"], e["f"]) + fee_extra_bar(v, e["sym"]):
                xb = fee_extra_bar(v, e["sym"])
                skip(eid, f"|f| {abs(e['f']) * 100:.3f}% fell under the bar" + (
                    f" ({self.cfg.base_bar(v, e['sym'], e['f']):g}% + {xb:.3f}% coin fee)" if xb > 0 else ""))
            elif self.cfg.min_interval_h > 0 and (interval_h(v, e["sym"]) or 0) < self.cfg.min_interval_h - 0.01:
                iv = interval_h(v, e["sym"])
                skip(eid, f"funding interval {iv:g} h < {self.cfg.min_interval_h:g} h" if iv else
                     "funding interval unknown (DRIFT_MIN_INTERVAL_H set)")
            else:
                todo.append(eid)
        if todo:
            total = sum(self._venue_margin(x, self.ex(x))[0] for x in self.cfg.venues if self.ex(x) is not None)
            self.book.roll_day(total)
            if self.book.day_halted():
                for eid in todo:
                    skip(eid, f"day loss limit ({self.book.day['pnl']:,.0f})")
                todo = []

        def side_of(eid):
            return self.cfg.open_side(self.events[eid]["f"])   # run-in leg / fade / follow (DRIFT_DIR)

        def read(eid):
            with self._idl_lock:
                c = self._prepped.pop(eid, None)
            if c and c[1][1] is None and self.now() - c[0] <= PREP_MAX_AGE_S:
                return c[1]                       # pre-T read (prep): no network on the entry path
            return self._read_entry(ex, self.events[eid]["sym"])

        if len(todo) > 1:
            reads = list(self.fire_pool.map(read, todo))
        else:
            reads = [read(eid) for eid in todo]
        plans = []
        if todo:
            eq, avail = self._venue_margin(v, ex)
            free = eq - self.book.margin_used(v)
            if avail is not None:                 # the exchange's own free margin, if lower
                free = min(free, avail)
            cand = []                    # (eid, side, bk, cap) that pass every check, in priority order
            for eid, (bk, why) in zip(todo, reads):
                e = self.events[eid]
                if why is None:
                    why = self._slot_skip(eid, v, e["T"], planned=len(cand))
                if why is None:
                    side = side_of(eid)
                    n, why = size_trade(self.cfg, eq, 1e18, bk, side)      # ceiling only (margin shared below)
                    if not why:
                        cand.append((eid, side, bk, n))
                        continue
                skip(eid, why)
            room = max(free, 0.0) * MARGIN_USE * self.cfg.lev
            sizes = split_sizes([c[3] for c in cand], room, self.cfg.min_notional)
            for (eid, side, bk, cap), n in zip(cand, sizes):
                if n <= 0:
                    skip(eid, f"margin split: ${room:,.0f} usable over {len(cand)} entries leaves < "
                              f"${self.cfg.min_notional:,.0f} (weakest dropped)")
                    continue
                plans.append({"eid": eid, "ex": ex, "side": side, "n": n, "bk": bk})
        for eid, why in skips:
            e = self.events.get(eid) or {}
            self.book.log({"k": "skip", "id": eid, "v": v, "sym": e.get("sym"), "f": e.get("f"), "T": e.get("T"),
                           "why": why})
            self.events.pop(eid, None)
        return plans

    def _fire_safe(self, plan):
        try:
            with self._lk(plan["eid"]):
                self._fire(plan)
        except Exception as ex:  # noqa: BLE001
            self.book.log({"k": "error", "id": plan["eid"], "step": "enter", "msg": f"fire: {ex}"[:200]})
            if not any(p.get("id") == plan["eid"] for p in list(self.book.open.values())):
                self.events.pop(plan["eid"], None)

    def _fire(self, plan):
        eid, ex, side, n, bk = plan["eid"], plan["ex"], plan["side"], plan["n"], plan["bk"]
        e = self.events.get(eid)
        if not e:
            return
        v, sym, f, T = e["v"], e["sym"], e["f"], e["T"]
        key = f"{v}|{sym}"
        fade = self.cfg.mode == "fade"
        try:
            if getattr(ex, "preset_stop", False):     # exchange stop rides on the opening order (Bitget)
                fill = ex.market(sym, side, n, bk=bk, stop=stop_px(mid_of(bk), side, self.cfg.stop_pct),
                                 tp=tp_px(mid_of(bk), side, self.cfg.tp_pct))
            else:
                fill = ex.market(sym, side, n, bk=bk)
            t_fill = self.now()
        except Exception as e:  # noqa: BLE001
            self.book.log({"k": "error", "id": eid, "v": v, "sym": sym, "step": "enter", "msg": str(e)[:200]})
            self.events.pop(eid, None)
            return
        # 12-10: queue the flip/close FIRST, so nothing below can leave a filled position without its timed exit
        self.push(T + (self.cfg.exit_s if fade else self.cfg.flip_s), eid, "close" if fade else "flip")
        pos = {"id": eid, "v": v, "sym": sym, "T": T, "f": f, "side": side, "usd": n, "qty": fill["qty"],
               "px": fill["px"], "fees": fill["fee"], "pnl": 0.0, "leg": "fade" if fade else "run", "mode": self.mode(),
               "stop": stop_px(fill["px"], side, self.cfg.stop_pct), "tp": tp_px(fill["px"], side, self.cfg.tp_pct),
               "in_by_s": None if fade else round(T - self.now(), 3),   # run leg filled this long before T
               "t_open": round(t_fill, 3)}
        with self.book.lock:       # 12-10: in the book before anything else can fail (the queued close needs it)
            self.book.open[key] = pos
        self.book.save()
        self._stop_on_exchange(ex, pos)
        t_ex = fill.get("t_ex")
        self.book.log({"k": "enter", **pos, "mid": mid_of(bk), "walk": walk_pct(bk, side, n),
                       "late_ms": round((t_fill - T) * 1000) if fade else None,     # fill confirmed (before the stop)
                       "ex_ms": round((t_ex - T) * 1000) if fade and t_ex else None,  # venue's own fill time
                       "logged_ms": round((self.now() - T) * 1000) if fade else None})

    def _stop_on_exchange(self, ex, pos):
        try:
            if pos.get("tp"):
                ex.set_stop(pos["sym"], pos["side"], pos["stop"], tp=pos["tp"])
            else:
                ex.set_stop(pos["sym"], pos["side"], pos["stop"])
        except Exception as e:  # noqa: BLE001
            self.book.log({"k": "warn", "id": pos["id"], "msg": f"exchange stop not set: {e}"[:200]})

    def _close_leg(self, pos, fill):
        """Realise the open leg at fill px; returns P&L of the leg (price only)."""
        return pos["side"] * pos["qty"] * (fill["px"] - pos["px"])

    def _flip(self, eid):
        e = self.events.get(eid)
        key = f"{e['v']}|{e['sym']}" if e else None
        pos = self.book.open.get(key) if key else None
        if not pos or pos.get("id") != eid or pos["leg"] != "run":
            return
        ex = self.ex(pos["v"])
        side = -pos["side"]
        try:
            bk = ex.book(pos["sym"])
            if ex.live:
                fill = ex.market(pos["sym"], side, 0, bk=bk, qty=2 * pos["qty"])
                fill = {**fill, "qty": fill["qty"] / 2}   # half closed the run leg, half opened the fade leg
            else:
                fill = ex.market(pos["sym"], side, 2 * pos["qty"] * mid_of(bk), bk=bk)
                fill = {"px": fill["px"], "qty": pos["qty"], "fee": fill["fee"]}
        except Exception as e2:  # noqa: BLE001
            self.book.log({"k": "error", "id": eid, "step": "flip", "msg": str(e2)[:200]})
            self.push(self.now(), eid, "close")   # couldn't flip: close the run leg now
            return
        leg_pnl = self._close_leg(pos, fill)
        funding = abs(pos["f"]) * pos["qty"] * fill["px"]   # paper: predicted f; live: reconciled later
        in_by = pos.get("in_by_s")
        missed = in_by is not None and in_by < self.cfg.fund_guard_s
        if missed:      # the run leg landed too late for the settlement snapshot: no funding
            funding = 0.0
        with self.book.lock:
            pos["pnl"] += leg_pnl + funding
            pos["fees"] += fill["fee"]
            pos.update({"leg": "fade", "side": side, "px": fill["px"], "qty": fill["qty"],
                        "stop": stop_px(fill["px"], side, self.cfg.stop_pct), "run_pnl": leg_pnl, "funding": funding})
        self._stop_on_exchange(ex, pos)
        self.book.save()
        self.book.log({"k": "flip", "id": eid, "px": fill["px"], "run_pnl": leg_pnl, "funding": funding, "fee": fill["fee"],
                       "late_ms": round((self.now() - pos["T"]) * 1000), "in_by_s": in_by, "funding_missed": missed})
        self.push(pos["T"] + self.cfg.exit_s, eid, "close")

    def _close(self, eid, why="exit"):
        e = self.events.get(eid) or {}
        key = f"{e.get('v')}|{e.get('sym')}" if e else next((k for k, p in self.book.open.items() if p["id"] == eid), None)
        pos = self.book.open.get(key) if key else None
        if not pos or pos.get("id") != eid:
            self.events.pop(eid, None)
            return
        ex = self.ex(pos["v"]) or (self.live.get(pos["v"]) if pos.get("mode") == "LIVE" else
                                   PaperExec(pos["v"], self.feed, 0))
        if ex is None:
            self.book.log({"k": "error", "id": eid, "step": "close", "msg": f"no executor for {pos['v']} (mode {pos.get('mode')})"})
            self.push(self.now() + 30, eid, "close")
            return
        if ex.live:
            self.book.log({"k": "closing", "id": eid, "v": pos["v"], "sym": pos["sym"], "why": why, "qty": pos["qty"],
                           "late_ms": round((self.now() - pos["T"] - self.cfg.exit_s) * 1000)})
        try:
            bk = ex.book(pos["sym"])
            if ex.live:
                fill = ex.market(pos["sym"], -pos["side"], 0, bk=bk, qty=pos["qty"], reduce=True)
                left = pos["qty"] - fill["qty"]
                if left > pos["qty"] * 1e-6:        # 12-10: partial close -> close the rest (never leave a remainder)
                    f2 = ex.market(pos["sym"], -pos["side"], 0, bk=None, qty=left, reduce=True)
                    q = fill["qty"] + f2["qty"]
                    fill = {"px": (fill["px"] * fill["qty"] + f2["px"] * f2["qty"]) / q, "qty": q,
                            "fee": fill["fee"] + f2["fee"]}
            else:
                fill = ex.market(pos["sym"], -pos["side"], pos["qty"] * mid_of(bk), bk=bk)
                fill = {"px": fill["px"], "qty": pos["qty"], "fee": fill["fee"]}
            if ex.live and hasattr(ex, "funding_between"):
                # 12-27 (MEXC): the funding the venue actually booked on this position, read after the close; a short
                # opened at T+1 s can still be inside MEXC's settlement snapshot. Goes into net as venue_funding.
                t0 = pos.get("t_open") or pos["T"]
                try:
                    vf, vrows = ex.funding_between(pos["sym"], pos["side"], t0 - 30, self.now() + 5)
                    fill["venue_funding"], fill["venue_funding_n"] = vf, len(vrows)
                except Exception as e3:  # noqa: BLE001
                    fill["venue_funding"] = None
                    self.book.log({"k": "warn", "id": eid, "msg": f"funding read failed: {e3}"[:200]})
        except Exception as e2:  # noqa: BLE001
            self.book.log({"k": "error", "id": eid, "step": "close", "msg": str(e2)[:200]})
            if ex.live and self._gone(ex, pos):      # 12-10: closed outside the book -> book it, stop retrying
                try:
                    bk = ex.book(pos["sym"])
                except Exception:  # noqa: BLE001
                    bk = None
                return self._close_external(eid, key, pos, bk, why)
            self.push(self.now() + 2, eid, "close")   # retry in 2 s; the exchange stop stays as the backstop
            return
        self._book_close(eid, key, pos, fill, why)

    def _gone(self, ex, pos):
        """True when the exchange no longer holds this position (closed by hand, by the exchange stop or by a
        liquidation): nothing left on the contract, or a position on the other side. A failed read = not gone."""
        if not hasattr(ex, "position"):
            return False
        try:
            q = ex.position(pos["sym"])
        except Exception:  # noqa: BLE001
            return False
        return abs(q) <= pos["qty"] * 1e-6 or (q > 0) != (pos["side"] > 0)

    def _close_external(self, eid, key, pos, bk, why):
        """12-10: the position was closed outside the book (Jerome closed two shorts by hand). Book it closed at the
        current mid (an ESTIMATE, flagged est=True; the real exit price is on the exchange) so the book stops
        holding its margin, and send no order."""
        m = mid_of(bk) if bk else pos["px"]
        fill = {"px": m, "qty": pos["qty"], "fee": abs(pos["qty"] * m) * coin_fee(pos["v"], pos["sym"])}
        self.book.log({"k": "warn", "id": eid, "msg": f"{pos['v']} {pos['sym']}: no position on the exchange, "
                                                       f"booked closed outside the book at mid {m:g} (estimate)"})
        self._book_close(eid, key, pos, fill, "external" if why == "exit" else f"external/{why}", est=True)

    def _book_close(self, eid, key, pos, fill, why, est=False):
        leg = self._close_leg(pos, fill)
        net = pos["pnl"] + leg - pos["fees"] - fill["fee"] + (fill.get("venue_funding") or 0.0)
        self.done.add(eid)
        with self.book.lock:
            self.book.open.pop(key, None)
            if pos.get("mode") != "LIVE":
                self.book.eq[pos["v"]] = self.book.eq.get(pos["v"], self.cfg.start_eq) + net
            else:
                self.book.live_pnl[pos["v"]] = self.book.live_pnl.get(pos["v"], 0.0) + net
            self.book.day["pnl"] = self.book.day.get("pnl", 0.0) + net
        self.book.save()
        self.book.log({"k": "close", "id": eid, "v": pos["v"], "sym": pos["sym"], "why": why, "leg": pos["leg"],
                       "px": fill["px"], "net": net, "ret_pct": net / pos["usd"] * 100, "usd": pos["usd"],
                       "funding": pos.get("funding", 0.0), "run_pnl": pos.get("run_pnl"), "fade_pnl": leg
                       if pos["leg"] == "fade" else None, "fees": pos["fees"] + fill["fee"], "mode": pos.get("mode"),
                       **({"venue_funding": fill["venue_funding"], "venue_funding_n": fill.get("venue_funding_n")}
                          if "venue_funding" in fill else {}),
                       **({"est": True} if est else {})})
        self.events.pop(eid, None)

    def settle_paid(self):
        """Book the venue's PAID funding rate for every finished BOTH trade (paper): adj = actual - booked, applied to
        the venue's paper equity and logged as a 'fund' row. Also back-corrects trades from before this existed."""
        lk = self.__dict__.setdefault("_fund_lock", threading.Lock())
        if not lk.acquire(blocking=False):      # one sweep at a time (no duplicate 'fund' rows)
            return
        try:
            self._settle_paid()
        finally:
            lk.release()

    def _settle_paid(self):
        tries = self.__dict__.setdefault("_fund_tries", {})
        for d in fund_due(load(self.book.dir), self.now()):
            n = tries.get(d["id"], 0)
            if n and self.now() < tries.get(d["id"] + ":next", 0):
                continue
            try:
                paid = paid_rate(self.feed, d["v"], d["sym"], d["T"])
            except Exception:  # noqa: BLE001
                paid = None
            tries[d["id"]] = n + 1
            tries[d["id"] + ":next"] = self.now() + FUND_RETRY_S
            if paid is None and n + 1 < FUND_TRIES:
                continue
            actual = 0.0 if d["missed"] else (-d["side"] * paid * d["notional"] if paid is not None else d["booked"])
            adj = actual - d["booked"]
            with self.book.lock:
                self.book.eq[d["v"]] = self.book.eq.get(d["v"], self.cfg.start_eq) + adj
                self.book.day["pnl"] = self.book.day.get("pnl", 0.0) + adj
            self.book.save()
            self.book.log({"k": "fund", "id": d["id"], "v": d["v"], "sym": d["sym"], "T": d["T"], "f_pred": d["f_pred"],
                           "f_paid": paid, "booked": round(d["booked"], 4), "actual": round(actual, 4),
                           "adj": round(adj, 4), "missed": d["missed"]})

    def check_stops(self):
        if not self._stopping.acquire(blocking=False):     # 12-10: the last check is still reading books
            return
        try:
            self._check_stops()
        finally:
            self._stopping.release()

    def _check_stops(self):
        for key, pos in list(self.book.open.items()):
            try:
                bk = self.feed.book(pos["v"], pos["sym"])
            except Exception:  # noqa: BLE001
                continue
            if not bk:
                continue
            m = mid_of(bk)
            if (pos["side"] > 0 and m <= pos["stop"]) or (pos["side"] < 0 and m >= pos["stop"]):
                self.book.log({"k": "stop", "id": pos["id"], "mid": m, "stop": pos["stop"], "leg": pos["leg"]})
                self.close(pos["id"], why="stop")
            elif pos.get("tp") and ((pos["side"] > 0 and m >= pos["tp"]) or (pos["side"] < 0 and m <= pos["tp"])):
                self.book.log({"k": "tp", "id": pos["id"], "mid": m, "tp": pos["tp"], "leg": pos["leg"]})
                self.close(pos["id"], why="tp")

    def flatten(self):
        for pos in list(self.book.open.values()):
            self.close(pos["id"], why="flatten")

    # -- watch list (12-09, Jerome: the report should show the settlements the book is waiting for)
    def depth_at(self, v, sym, side):
        """Live book read for the watch list (cached WATCH_DEPTH_TTL_S): entry walk at $1k, flip walk at $2k, and the
        largest size whose entry + 2x flip walk stays inside the slippage cap (what the book would let us trade)."""
        hit = self._depth.get((v, sym))
        now = self.now()
        if hit and now - hit[0] < WATCH_DEPTH_TTL_S:
            bk = hit[1]
        else:
            try:
                bk = self.feed.book(v, sym)
            except Exception:  # noqa: BLE001
                bk = None
            self._depth[(v, sym)] = (now, bk)
        if not bk:
            return {}
        w1, w2 = walk_pct(bk, side, 1000.0), walk_pct(bk, -side, 2000.0)
        return {"walk_1k": None if w1 is None else round(w1, 4), "flip_walk_2k": None if w2 is None else round(w2, 4),
                "cap_usd": round(depth_cap(bk, side, self.cfg.slip_cap, hi=self.cfg.max_notional * 2), 0)}

    def watch_rows(self, depth=False):
        """What the book expects at the coming settlements: every settlement it tracks (waiting to enter / open) plus
        every next settlement within WATCH_AHEAD_S whose |f| is at least WATCH_NEAR x the bar ('under bar' = would be
        skipped if it stayed there). depth=True adds a live book read for those within WATCH_DEPTH_S."""
        now, fade = self.now(), self.cfg.mode == "fade"
        out, open_by_id = {}, {p.get("id"): p for p in list(self.book.open.values())}
        seen = [(eid, e["v"], e["sym"], e["T"], e.get("f") or 0.0, e) for eid, e in list(self.events.items())]
        for v, rows in list(self.ahead.items()):
            seen += [(f"{v}|{sym}|{T}", v, sym, T, f, None) for sym, f, T in rows if T > now]
        for eid, v, sym, T, f, e in seen:
            if eid in out or (e is None and eid in self.done):
                continue
            side = self.cfg.open_side(f)
            if self.cfg.mode == "fade" and self.cfg.side != "both" and (side == -1) != (self.cfg.side == "short"):
                continue
            pos = open_by_id.get(eid)
            bar = self.cfg.base_bar(v, sym) + fee_extra_bar(v, sym)
            clears = abs(f) * 100 >= bar
            status = (f"open {pos.get('leg')}" if pos else "entering" if e.get("entered") else "waiting") if e \
                else ("ahead" if clears else "under bar")
            if not pos and not (e and e.get("entered")) and self.cfg.min_interval_h > 0:
                iv = interval_h(v, sym)          # same check _plan makes at entry (cached 300 s)
                if (iv or 0) < self.cfg.min_interval_h - 0.01:
                    clears, status = False, (f"skipped: {iv:g}h funding" if iv else "skipped: interval unknown")
            r = {"id": eid, "v": v, "sym": sym, "T": T, "f": f, "thr": round(bar, 4), "fee": coin_fee(v, sym), "clears": clears,
                 "side": side, "enter_at": T + self.cfg.flip_s if fade else T - self.cfg.lead_s, "status": status}
            if depth and not pos and T - now <= WATCH_DEPTH_S:
                r.update(self.depth_at(v, sym, side))
            out[eid] = r
        return sorted(out.values(), key=lambda r: (r["T"], -abs(r["f"]), r["v"], r["sym"]))

    def write_watch_bg(self):
        if not self._watching.acquire(blocking=False):      # the last one is still reading books
            return
        try:
            self.write_watch(depth=True)
        finally:
            self._watching.release()

    def write_watch(self, depth=False):
        p = os.path.join(self.book.dir, WATCH_FILE)
        try:
            with open(p + ".tmp", "w") as fh:
                json.dump({"ts": self.now(), "thr": self.cfg.thr, "events": self.watch_rows(depth)}, fh)
            os.replace(p + ".tmp", p)
        except OSError as e:
            self.book.log({"k": "warn", "msg": f"watching.json: {e}"[:200]})

    # -- loop
    def run(self, hours=1e9):
        self.book.log({"k": "start", "pid": os.getpid(), "mode": self.mode(), "venues": self.cfg.venues,
                       "live_execs": sorted(self.live), "cfg": {k: v for k, v in vars(self.cfg).items()}})
        print("setup:", self.feed.setup(), flush=True)
        for pos in self.book.open.values():   # restart: re-queue what was open (past the exit time: close now)
            self.events[pos["id"]] = {"v": pos["v"], "sym": pos["sym"], "T": pos["T"], "f": pos["f"], "entered": True}
            late = self.now() >= pos["T"] + self.cfg.exit_s
            what = "flip" if pos["leg"] == "run" and not late else "close"
            self.push(pos["T"] + (self.cfg.flip_s if what == "flip" else self.cfg.exit_s), pos["id"], what)
        stop_evt = threading.Event()
        for v in self.cfg.venues:
            threading.Thread(target=self.refresher, args=(v, stop_evt), daemon=True).start()
        end = self.now() + hours * 3600
        last_stop = last_beat = last_fund = last_watch = last_due = 0
        try:
            while self.now() < end:
                try:
                    last_stop, last_beat, last_fund, last_watch, last_due = self._tick(
                        last_stop, last_beat, last_fund, last_watch, last_due)
                except Exception as ex:  # noqa: BLE001   (12-10: the loop must never die; log and keep going)
                    try:
                        self.book.log({"k": "error", "step": "loop", "msg": repr(ex)[:300]})
                    except Exception:  # noqa: BLE001
                        pass
                    time.sleep(1)
                time.sleep(0.02)
        finally:
            stop_evt.set()

    def _tick(self, last_stop, last_beat, last_fund, last_watch, last_due):
        if os.path.exists(os.path.join(self.book.dir, "FLATTEN")):
            os.remove(os.path.join(self.book.dir, "FLATTEN"))
            self.flatten()
        now = self.now()
        due = []
        with self.hlock:
            while self.heap and self.heap[0][0] <= now:
                due.append(heapq.heappop(self.heap))
        self.dispatch(due)
        if now - last_stop >= self.cfg.stop_poll_s and self.book.open:
            self.submit(self.pool, self.check_stops)
            last_stop = now
        if now - last_due >= 5 and self.book.open:
            self.overdue()
            last_due = now
        if now - last_fund >= 60 and self.cfg.mode != "fade":
            self.submit(self.pool, self.settle_paid)
            last_fund = now
        if now - last_watch >= WATCH_EVERY_S:
            self.submit(self.pool, self.write_watch_bg)
            last_watch = now
        if now - last_beat > 600:
            self.book.log({"k": "beat", "mode": self.mode(), "watching": len(self.events),
                           "open": len(self.book.open), "eq": self.book.eq, "day": self.book.day,
                           "killed": self.book.killed()})
            last_beat = now
        return last_stop, last_beat, last_fund, last_watch, last_due


# ---------------------------------------------------------------- reports + commands
ONCE = ("enter", "flip", "close", "fund")     # one row per trade id; a repeat is a duplicate write


def dedupe(rows):
    """Drop repeated enter/flip/close/fund rows of the same trade id (first kept)."""
    seen, out = set(), []
    for r in rows:
        if r.get("k") in ONCE and r.get("id") is not None:
            key = (r["k"], r["id"])
            if key in seen:
                continue
            seen.add(key)
        out.append(r)
    return out


def ledger(rows, day):
    """(realised LIVE net per venue, net of every close on UTC date `day`) from a book's rows."""
    lp, dp = {}, 0.0
    # 12-12 (Jerome cleared a day-loss halt): closes on `day` before the latest day_reset row of that day leave the
    # day P&L (they stay in live_pnl)
    cut = max([r.get("t", 0) for r in rows if r.get("k") == "day_reset" and day
               and time.strftime("%Y-%m-%d", time.gmtime(r.get("t", 0))) == day] or [0])
    for r in rows:
        if r.get("k") in ("fund", "close") and r.get("t", 0) < cut:
            if r.get("k") == "close" and r.get("net") is not None and r.get("mode") == "LIVE":
                lp[r["v"]] = lp.get(r["v"], 0.0) + r["net"]
            continue
        if r.get("k") == "fund" and r.get("adj") is not None:      # paid-funding correction (paper BOTH books)
            if day and time.strftime("%Y-%m-%d", time.gmtime(r.get("t", 0))) == day:
                dp += r["adj"]
            continue
        if r.get("k") != "close" or r.get("net") is None:
            continue
        if r.get("mode") == "LIVE":
            lp[r["v"]] = lp.get(r["v"], 0.0) + r["net"]
        if day and time.strftime("%Y-%m-%d", time.gmtime(r.get("t", 0))) == day:
            dp += r["net"]
    return lp, dp


def load(d, raw=False):
    out = []
    p = os.path.join(d, "trades.jsonl")
    if os.path.exists(p):
        for ln in open(p):
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    return out if raw else dedupe(out)


# 12-09 ~12:50 Jerome: a fade book's complete history = its short-only predecessor (stopped 09:20 UTC 12-09) + itself
HISTORY_OF = {"drift_fade15": ("drift_short15",), "drift_fade2": ("drift_short2",), "drift_fade1": ("drift_short1",)}
PERIOD = {"drift_short15": "short-only", "drift_short2": "short-only", "drift_short1": "short-only"}


BACKFILL_FILE = "backfill.jsonl"
BACKFILL_PERIOD = "recorder backfill"


def backfill_rows(cfg, live_lines, before):
    """Fade trades the book would have taken on settlements the fundlive recorder read before the book (and its
    predecessors) existed: decision on the recorder's predicted f (cfg bar per venue, cfg venues), open the fade side
    at the T+1 s read, close at the T+exit read, $max_notional priced on the recorder's $2k VWAP (smallest size it
    reads), taker fee both sides, no funding. No stop (reads are too sparse). -> enter + close rows."""
    exit_s = int(cfg.get("exit_s") or 120)
    venues = cfg.get("venues") or DEFAULT_VENUES
    usd = float(cfg.get("max_notional") or 1000)
    vthr = {kv.split("=")[0].strip(): float(kv.split("=")[1]) for kv in (cfg.get("venue_thr") or "").split(",") if "=" in kv}
    snaps, done = {}, {}
    for ln in live_lines:
        if '"snap"' not in ln and '"done"' not in ln:
            continue
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if r.get("k") == "snap" and not r.get("err") and r.get("o") in (1, exit_s):
            snaps.setdefault(r["id"], {})[r["o"]] = r
        elif r.get("k") == "done":
            done[r["id"]] = r
    out = []
    for i, e in sorted(done.items(), key=lambda x: x[1]["T"]):
        v, f, T = e["v"], e.get("f_pred") or 0.0, e["T"]
        if v not in venues or T + exit_s >= before or abs(f) * 100 < vthr.get(v, cfg.get("thr") or 1.0):
            continue
        side = -1 if f > 0 else 1                  # the receiver ...
        side = side if cfg.get("dir") == "follow" else -side   # fade opens against it, follow (12-14) with it
        S = snaps.get(i, {})
        pin, pout = fundlive.price(S.get(1), side, 2000), fundlive.price(S.get(exit_s), -side, 2000)
        if not pin or not pout:
            continue
        fee = fundxv.FEES.get(v, 0.0)
        qty = usd / pin
        fade = side * qty * (pout - pin)
        fees = usd * fee + qty * pout * fee
        net = fade - fees
        bid = f"{i}@recorder"
        out.append({"t": S[1]["t"], "k": "enter", "id": bid, "v": v, "sym": e["sym"], "T": T, "f": f, "side": side,
                    "usd": usd, "qty": qty, "px": pin, "fees": usd * fee, "leg": "fade", "mode": "BACKFILL"})
        out.append({"t": S[exit_s]["t"], "k": "close", "id": bid, "v": v, "sym": e["sym"], "why": "exit", "leg": "fade",
                    "px": pout, "net": net, "ret_pct": net / usd * 100, "usd": usd, "funding": 0.0, "run_pnl": None,
                    "fade_pnl": fade, "fees": fees, "mode": "BACKFILL"})
    return out


def load_history(d):
    """Rows of the book's earlier dirs (HISTORY_OF, siblings of d) then its own, every row tagged 'period'
    (earlier ids get '@<dir>' so they never join the book's own rows). -> (rows, [period names in order])."""
    name = os.path.basename(os.path.normpath(d))
    own = "both sides" if name in HISTORY_OF else "paper"
    out, periods = [], []
    bf = os.path.join(d, BACKFILL_FILE)
    if os.path.exists(bf):
        rs = [json.loads(ln) for ln in open(bf) if ln.strip()]
        if rs:
            periods.append(BACKFILL_PERIOD)
            out += [{**r, "period": BACKFILL_PERIOD} for r in rs]
    for prev in HISTORY_OF.get(name, ()):
        pd = os.path.join(os.path.dirname(os.path.normpath(d)), prev)
        rs = [r for r in load(pd) if r.get("k") != "start"]
        if not rs:
            continue
        per = PERIOD.get(prev, prev)
        periods.append(per)
        out += [{**r, "period": per, **({"id": f"{r['id']}@{prev}"} if r.get("id") else {})} for r in rs]
    rows = load(d)
    if periods:
        periods.append(own or "paper")
        rows = [{**r, "period": own} for r in rows]
    return out + rows, periods


WATCH_FILE, WATCH_EVERY_S, WATCH_STALE_S = "watching.json", 15, 120
WATCH_NEAR = 0.5            # watch list also shows coins at >= half the bar (would be skipped if they stay under it)
WATCH_AHEAD_S = 8 * 3600    # next settlements up to 8 h out
WATCH_DEPTH_S = 3600        # live book read for settlements within 1 h
WATCH_DEPTH_TTL_S = 120


def load_watch(d, now=time.time):
    """The run process's watch list (watching.json) -> (rows, age_s) or ([], None) when there is none."""
    try:
        w = json.load(open(os.path.join(d, WATCH_FILE)))
    except (OSError, ValueError):
        return [], None
    return w.get("events") or [], now() - (w.get("ts") or 0)


FEED_ALIVE_S = 900          # the run loop logs a beat every 600 s: older than this = not running
FEED_CLOSES = 100


def _stats(rs):
    if not rs:
        return {"n": 0}
    net = [r.get("net") or 0.0 for r in rs]
    ret = sorted(r.get("ret_pct") or 0.0 for r in rs)
    return {"n": len(rs), "net": round(sum(net), 2), "mean_pct": round(sum(ret) / len(ret), 3),
            "median_pct": round(ret[len(ret) // 2], 3), "win_pct": round(sum(1 for x in net if x > 0) / len(net) * 100, 1),
            "funding": round(sum(r.get("funding") or 0 for r in rs), 2),
            "funding_pred": round(sum(r.get("funding_pred", r.get("funding")) or 0 for r in rs), 2),
            "paid_known": sum(1 for r in rs if r.get("f_paid") is not None),
            "run": round(sum(r.get("run_pnl") or 0 for r in rs), 2),
            "fade": round(sum(r.get("fade_pnl") or 0 for r in rs), 2),
            "fees": round(sum(r.get("fees") or 0 for r in rs), 2)}


def book_label(cfg):
    if (cfg or {}).get("real"):      # 12-09 Jerome: the live book must be unmistakable on the dashboard
        return "LIVE " + book_label({**cfg, "real": False})
    if (cfg or {}).get("mode") == "fade":
        side = cfg.get("side") or "both"
        word = "FOLLOW" if cfg.get("dir") == "follow" else "FADE"
        ex = cfg.get("exit_s") or 0
        lab = f"{word} {'short-only ' if side == 'short' else 'long-only ' if side == 'long' else ''}" \
              + (f"{ex / 3600:g} h cap" if ex >= 3600 else f"{ex / 60:g} min")
        if cfg.get("tp_pct"):
            lab += f" TP {cfg['tp_pct']:g} / SL {cfg.get('stop_pct') or 0:g}"
        return lab
    lead = (cfg or {}).get("lead_s")
    if lead is None or lead == 900:
        return "BOTH"
    return f"BOTH {lead / 60:g} min lead" if lead >= 60 else f"BOTH {lead:g} s lead"


def book_feed(d, now=time.time, keep_closes=False):
    """Read-only summary of one book dir (state.json + trades.jsonl) for the Supermeme dashboard."""
    name = os.path.basename(os.path.normpath(d))
    if not os.path.exists(os.path.join(d, "trades.jsonl")):
        return {"name": name, "dir": d, "exists": False}
    rows, periods = load_history(d)
    own_rows = [r for r in rows if r.get("k") == "start"]
    st = {}
    try:
        st = json.load(open(os.path.join(d, "state.json")))
    except (OSError, ValueError):
        pass
    starts = own_rows
    cfg = (starts[-1].get("cfg") if starts else {}) or {}
    keep = ("mode", "side", "dir", "tp_pct", "thr", "hourly_thr", "venue_thr", "venues", "lead_s", "min_lead_s", "fund_guard_s", "flip_s", "exit_s", "lev", "size_x",
            "max_notional", "min_notional", "slip_cap", "stop_pct", "day_loss_pct", "start_eq", "real")
    cfg = {k: cfg.get(k) for k in keep if k in cfg}
    venues = cfg.get("venues") or DEFAULT_VENUES
    eq = st.get("eq") or {}
    start_eq = cfg.get("start_eq") or 1000
    closes = with_paid(rows)          # funding / net at the venue's PAID rate once known
    by = {}
    for r in closes:
        by.setdefault(r.get("v"), []).append(r)
    skips = {}
    for r in rows:
        if r.get("k") == "skip":
            w = str(r.get("why", "")).split(" (")[0].split(" $")[0].split(" |f|")[0]
            if w.startswith("|f|"):
                w = "|f| fell under the bar"
            skips[w] = skips.get(w, 0) + 1
    last_ts = rows[-1].get("t") if rows else None
    start_usd = start_eq * len(venues)
    live_start = None
    if cfg.get("real"):     # live book: real account equity at the first day roll, not the paper placeholders
        live_start = next((r["day"]["start"] for r in rows if r.get("k") == "beat"
                           and ((r.get("day") or {}).get("start") or 0) > 0), None) \
            or ((st.get("day") or {}).get("start") or None)
        if live_start:
            start_usd = live_start
    # 12-12 (Jerome moved $100 out of the Bitget drift account): transfer rows (drifttrader/transfer.py) move NAV and
    # per-venue equity but never live_pnl / day P&L / the halt (those read close/fund rows only)
    transfers = [r for r in rows if r.get("k") == "transfer"]
    curve, nav = [], start_usd
    for r in sorted(closes + transfers, key=lambda x: x.get("t") or 0):
        nav += (r.get("usd") or 0.0) if r.get("k") == "transfer" else (r.get("net") or 0.0)
        curve.append([r.get("t"), round(nav, 2)])
    enters = {r.get("id"): r for r in rows if r.get("k") == "enter"}
    out_closes = []
    for r in closes[-FEED_CLOSES:][::-1]:
        e = enters.get(r.get("id")) or {}
        out_closes.append({"t": r.get("t"), "id": r.get("id"), "v": r.get("v"), "sym": r.get("sym"),
                           "T": e.get("T"), "f": e.get("f"), "side": e.get("side"), "usd": r.get("usd"),
                           "why": r.get("why"), "net": r.get("net"), "ret_pct": r.get("ret_pct"),
                           "funding": r.get("funding"), "funding_pred": r.get("funding_pred"),
                           "f_paid": r.get("f_paid"), "run_pnl": r.get("run_pnl"), "fade_pnl": r.get("fade_pnl"),
                           "fees": r.get("fees"), "late_ms": e.get("late_ms"), "walk": e.get("walk"),
                           "period": r.get("period")})
    if periods:     # paper equity across the whole history: own equity + earlier books' realised P&L per venue
        eq = dict(eq)
        for r in closes:
            if r.get("period") != periods[-1]:
                eq[r.get("v")] = eq.get(r.get("v"), start_eq) + (r.get("net") or 0.0)
    if cfg.get("real") and not live_start:      # 12-28: no day roll yet (no signal since start) -> read the venues now
        cur = live_equity_now(venues)
        if cur:
            live_start = start_usd = cur - sum(r.get("net") or 0.0 for r in closes) - sum(
                r.get("usd") or 0.0 for r in transfers)
            curve = [[t, round(x - (start_eq * len(venues)) + start_usd, 2)] for t, x in curve]
    if live_start:
        eq = {v: live_start / len(venues) + sum(r.get("net") or 0.0 for r in by.get(v, []))
              + sum(r.get("usd") or 0.0 for r in transfers if r.get("v") == v) for v in venues}
        start_eq = live_start / len(venues)
    first_t = next((r.get("t") for r in rows if r.get("t")), None)
    return {"name": name, "dir": d, "exists": True, "cfg": cfg,
            "label": book_label(cfg) + (f" (incl. {', '.join(periods[:-1])})" if periods else ""),
            "periods": {p: _stats([r for r in closes if r.get("period") == p]) for p in periods},
            "mode": "LIVE" if cfg.get("real") else "DRY", "killed": os.path.exists(os.path.join(d, "KILL")),
            "running": bool(last_ts and now() - last_ts < FEED_ALIVE_S), "last_ts": last_ts,
            "started_ts": first_t if periods else (starts[0].get("t") if starts else None), "restarts": max(len(starts) - 1, 0),
            "start_usd": start_usd, "nav_usd": round(sum(eq.get(v, start_eq) for v in venues), 2),
            "eq": {v: round(eq.get(v, start_eq), 2) for v in venues}, "day": st.get("day"),
            "open": list((st.get("open") or {}).values()), "stats": {"ALL": _stats(closes),
            **{v: _stats(rs) for v, rs in sorted(by.items())}}, "closes": out_closes, "equity": curve,
            "skips": dict(sorted(skips.items(), key=lambda x: -x[1])),
            "transfers": [{"t": r.get("t"), "v": r.get("v"), "usd": r.get("usd"), "note": r.get("note")}
                          for r in transfers],
            "errors": sum(1 for r in rows if r.get("k") == "error"),
            "stops": sum(1 for r in rows if r.get("k") == "stop"),
            "settlements_seen": len(closes) + sum(skips.values()),
            "watching": (w := load_watch(d, now))[0], "watch_age_s": None if w[1] is None else round(w[1], 1),
            **({"_closes": closes} if keep_closes else {})}


_LIVE_EQ = {}


def live_equity_now(venues, max_age=300):
    """Summed real equity of a live book's venues from the keys in env (read-only, cached max_age s, fail soft -> None).
    Feed only: a live book shows its real equity before its first day roll (12-28, MEXC book at $162, not 1000)."""
    key = ",".join(sorted(venues or []))
    c = _LIVE_EQ.get(key)
    if c and time.time() - c[0] <= max_age:
        return c[1]
    tot = None
    try:
        ex = live_execs(os.environ, None, 1)
        vals = [ex[v].equity() for v in (venues or []) if v in ex]
        tot = sum(vals) if vals and all(x is not None for x in vals) else None
    except Exception:  # noqa: BLE001
        tot = None
    _LIVE_EQ[key] = (time.time(), tot)
    return tot


def merge_feeds(fs, label=None):
    """12-28 Jerome ('just add it to the live trader'): show several live book dirs (drift_live + drift_mexc) as ONE
    dashboard book. Display only: each dir keeps its own process, ledger and state; trades keep their venue, per-venue
    stats stay apart, ALL is recomputed over every close, NAV / equity curve are summed."""
    fs = [f for f in fs if f.get("exists")]
    if not fs:
        return {"name": "+".join(f.get("name", "") for f in fs), "exists": False}
    if len(fs) == 1:
        f = dict(fs[0]); f.pop("_closes", None)
        return f
    a = fs[0]
    closes = sorted([r for f in fs for r in f.get("_closes", [])], key=lambda r: r.get("t") or 0)
    venues = []
    for f in fs:
        for v in (f.get("cfg") or {}).get("venues") or []:
            if v not in venues:
                venues.append(v)
    ev = []                                   # equity curve: sum of each book's step curve
    for i, f in enumerate(fs):
        prev = f.get("start_usd") or 0.0
        for t, x in f.get("equity") or []:
            ev.append((t or 0, i, x - prev))
            prev = x
    nav, curve = sum(f.get("start_usd") or 0.0 for f in fs), []
    for t, _i, dx in sorted(ev):
        nav += dx
        curve.append([t, round(nav, 2)])
    stats = {"ALL": _stats(closes)}
    for f in fs:
        stats.update({k: v for k, v in (f.get("stats") or {}).items() if k != "ALL"})
    skips = {}
    for f in fs:
        for k, n in (f.get("skips") or {}).items():
            skips[k] = skips.get(k, 0) + n
    ages = [f.get("watch_age_s") for f in fs if f.get("watch_age_s") is not None]
    cfg = dict(a.get("cfg") or {}, venues=venues)
    return {**{k: v for k, v in a.items() if k != "_closes"}, "name": "+".join(f["name"] for f in fs),
            "dir": "+".join(f["dir"] for f in fs), "cfg": cfg, "books": [{"name": f["name"], "cfg": f.get("cfg"),
            "label": f.get("label"), "nav_usd": f.get("nav_usd"), "day": f.get("day"), "killed": f.get("killed"),
            "running": f.get("running")} for f in fs],
            "label": label or (a.get("label", "") + " (" + ", ".join(v.upper() for v in venues) + ")"),
            "mode": "LIVE" if any(f.get("mode") == "LIVE" for f in fs) else a.get("mode"),
            "killed": any(f.get("killed") for f in fs), "running": any(f.get("running") for f in fs),
            "last_ts": max((f.get("last_ts") or 0) for f in fs) or None,
            "start_usd": round(sum(f.get("start_usd") or 0.0 for f in fs), 2),
            "nav_usd": round(sum(f.get("nav_usd") or 0.0 for f in fs), 2),
            "eq": {k: v for f in fs for k, v in (f.get("eq") or {}).items()},
            "open": [p for f in fs for p in f.get("open") or []], "stats": stats,
            "closes": sorted([c for f in fs for c in f.get("closes") or []], key=lambda c: -(c.get("t") or 0))[:FEED_CLOSES],
            "equity": curve, "skips": dict(sorted(skips.items(), key=lambda x: -x[1])),
            "transfers": sorted([x for f in fs for x in f.get("transfers") or []], key=lambda x: x.get("t") or 0),
            "errors": sum(f.get("errors") or 0 for f in fs), "stops": sum(f.get("stops") or 0 for f in fs),
            "settlements_seen": sum(f.get("settlements_seen") or 0 for f in fs),
            "watching": [w for f in fs for w in f.get("watching") or []], "watch_age_s": max(ages) if ages else None}


def feed_entry(spec, now=time.time):
    """One --dirs entry: 'dir' = one book; 'dirA+dirB' = those books merged into one dashboard book."""
    parts = [x for x in spec.split("+") if x]
    if len(parts) == 1:
        return book_feed(parts[0], now)
    return merge_feeds([book_feed(d, now, keep_closes=True) for d in parts])


def drift_feed(dirs, now=time.time):
    return {"built_ts": now(), "books": [feed_entry(d, now) for d in dirs]}


def trader_procs():
    """{'run:<dir>' | 'serve': [pid]} for trader.py processes on this machine (helpers have no ps)."""
    out, mine, p = {}, set(), os.getpid()
    while p > 1 and p not in mine:          # this process and its parents (a wrapper's argv also names trader.py)
        mine.add(p)
        try:
            p = int(open(f"/proc/{p}/stat").read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) in mine:
            continue
        try:
            argv = open(f"/proc/{pid}/cmdline", "rb").read().decode(errors="replace").split("\0")
        except OSError:
            continue
        if not any(x.endswith("trader.py") for x in argv):
            continue
        if "run" in argv:
            d = argv[argv.index("--dir") + 1] if "--dir" in argv and argv.index("--dir") + 1 < len(argv) else "/data/drift"
            out.setdefault("run:" + os.path.normpath(d), []).append(int(pid))
        elif "serve" in argv:
            out.setdefault("serve", []).append(int(pid))
    return out


def cmd_end(a):
    """Stop the run process of one book (--dir). Its state.json and trades.jsonl stay; open paper positions are
    re-queued when the book is started again."""
    import signal
    pids = trader_procs().get("run:" + os.path.normpath(a.dir), [])
    for pid in pids:
        os.kill(pid, signal.SIGTERM)
    print(f"{a.dir}: stopped {len(pids)} run process(es) {pids}")


CFG_ENV = {"thr": "DRIFT_THR", "venue_thr": "DRIFT_VENUE_THR", "venues": "DRIFT_VENUES", "lead_s": "DRIFT_LEAD_S",
           "min_lead_s": "DRIFT_MIN_LEAD_S", "flip_s": "DRIFT_FLIP_S", "exit_s": "DRIFT_EXIT_S", "mode": "DRIFT_MODE",
           "side": "DRIFT_SIDE", "lev": "DRIFT_LEV", "size_x": "DRIFT_SIZE_X", "max_notional": "DRIFT_MAX_NOTIONAL",
           "min_notional": "DRIFT_MIN_NOTIONAL", "slip_cap": "DRIFT_SLIP_CAP", "stop_pct": "DRIFT_STOP_PCT",
           "stop_poll_s": "DRIFT_STOP_POLL_S", "day_loss_pct": "DRIFT_DAY_LOSS_PCT", "start_eq": "DRIFT_START_EQ",
           "min_turn": "DRIFT_MIN_TURN", "every": "DRIFT_REFRESH_S", "fund_guard_s": "DRIFT_FUND_GUARD_S",
           "max_open": "DRIFT_MAX_OPEN", "min_interval_h": "DRIFT_MIN_INTERVAL_H",
           "hourly_thr": "DRIFT_HOURLY_THR", "dir": "DRIFT_DIR", "tp_pct": "DRIFT_TP_PCT"}


RESTART_OVERRIDE = ("DRIFT_MIN_INTERVAL_H", "DRIFT_MAX_NOTIONAL", "DRIFT_SIZE_X", "DRIFT_THR", "DRIFT_VENUES",
                    "DRIFT_HOURLY_THR", "DRIFT_SIDE", "DRIFT_DIR", "DRIFT_TP_PCT", "DRIFT_LEV", "DRIFT_FLIP_S")   # other stray DRIFT_* in the caller's env are ignored
# 12-12 DRIFT_SIDE added (Jerome after the hourly-squeeze day: live short fades only, 4 h+ coins only)
# 12-14 DRIFT_LEV added (Jerome: live back on at 1x; the executors set the symbol's exchange leverage to cfg.lev on
# the first entry of each symbol in a new process: Bybit set-leverage, Bitget set-leverage, isolated)


def restart_env(cfg, base):
    """Env that rebuilds a book's config from its last start row (cfg dict). Live only if base carries the confirm."""
    env = {k: v for k, v in base.items() if not k.startswith("DRIFT_")}
    for k, name in CFG_ENV.items():
        if cfg.get(k) is None:
            continue
        v = cfg[k]
        env[name] = ",".join(v) if isinstance(v, list) else (f"{v:g}" if isinstance(v, float) else str(v))
    for name in RESTART_OVERRIDE:     # 12-10: these, given on the restart command, override the last start
        if name in base:
            env[name] = base[name]
    if cfg.get("alloc"):
        env["DRIFT_ALLOC"] = ",".join(f"{k}={v:g}" for k, v in cfg["alloc"].items())
    if cfg.get("real"):
        if base.get("DRIFT_LIVE_CONFIRM") != LIVE_CONFIRM:
            return None
        env["DRIFT_LIVE_CONFIRM"] = LIVE_CONFIRM
    return env


def cmd_restart(a):
    """Restart books onto the trader.py on disk with the SAME config as their last start (12-09: one command after a
    code push instead of retyping every book's env). Each book keeps its log file (its current stdout, else
    /data/<dir name>.log). A live book is restarted only if DRIFT_LIVE_CONFIRM is given on this command; otherwise
    it is left running untouched."""
    import signal
    import subprocess
    me = os.path.abspath(__file__)
    for d in [x for x in a.dirs.split(",") if x]:
        rows = [r for r in load(d) if r.get("k") == "start"] if os.path.exists(os.path.join(d, "trades.jsonl")) else []
        if not rows:
            print(f"{d}: never started, left alone")
            continue
        cfg = rows[-1].get("cfg") or {}
        env = restart_env(cfg, os.environ)
        if env is None:
            print(f"{d}: LIVE book, left running (add DRIFT_LIVE_CONFIRM=... to this command to restart it)")
            continue
        pids = trader_procs().get("run:" + os.path.normpath(d), [])
        log = os.path.normpath(d) + ".log"          # /data/drift_fade15 -> /data/drift_fade15.log
        for pid in pids:
            try:
                t = os.readlink(f"/proc/{pid}/fd/1")
                if t.startswith("/") and os.path.exists(t):
                    log = t
            except OSError:
                pass
            os.kill(pid, signal.SIGTERM)
        for _ in range(100):           # wait for the old process to exit (run.lock released)
            if not trader_procs().get("run:" + os.path.normpath(d)):
                break
            time.sleep(0.1)
        else:
            print(f"{d}: old process {pids} did not exit, NOT restarted")
            continue
        fh = open(log, "a")
        p = subprocess.Popen([sys.executable, "-u", me, "run", "--dir", d], stdout=fh, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, cwd=os.path.dirname(me), env=env, start_new_session=True)
        print(f"{d}: restarted (old {pids or 'none'} -> pid {p.pid}, {'LIVE' if cfg.get('real') else 'paper'}, "
              f"log {log})")


def cmd_books(a):
    """One line per paper book: process alive, last log line, closed trades, equity. Plus the dashboard feed process."""
    procs = trader_procs()
    for d in [y for x in a.dirs.split(",") for y in x.split("+") if y]:
        f = book_feed(d)
        pids = procs.get("run:" + os.path.normpath(d), [])
        if not f.get("exists"):
            print(f"{d}: no trades log (not started){'  pid ' + str(pids) if pids else ''}")
            continue
        s_ = f["stats"]["ALL"]
        age = time.time() - f["last_ts"] if f.get("last_ts") else None
        print(f"{d} [{f['label']}]: {'RUNNING pid ' + str(pids) if pids else 'NOT RUNNING'}, last log {age / 60:.0f} min ago, "
              f"{s_['n']} closed" + (f" (mean {s_['mean_pct']:+.2f}%, net ${s_['net']:+,.2f})" if s_["n"] else "") +
              f", {len(f['open'])} open, equity ${f['nav_usd']:,.0f} of ${f['start_usd']:,.0f}")
    print(f"dashboard feed (serve): {'RUNNING pid ' + str(procs['serve']) if procs.get('serve') else 'NOT RUNNING'}")


def cmd_serve(a):
    """Read-only HTTP feed of the paper books for the Supermeme dashboard, on Fly's private network
    ([::]:PORT, the app has no public services). GET /api/feed; nothing can be changed through it."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    dirs = [x for x in a.dirs.split(",") if x]
    import signal
    for pid in trader_procs().get("serve", []):   # one feed at a time: starting serve replaces the old one
        try:
            os.kill(pid, signal.SIGTERM)
            print(f"stopped old serve pid {pid}", flush=True)
        except OSError:
            pass
    time.sleep(1)
    cache = {"t": 0.0, "body": b""}
    lock = threading.Lock()

    class H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.split("?")[0] not in ("/api/feed", "/"):
                self.send_error(404)
                return
            with lock:
                if time.time() - cache["t"] > 15:
                    cache["body"] = json.dumps(drift_feed(dirs), separators=(",", ":")).encode()
                    cache["t"] = time.time()
                body = cache["body"]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class S6(ThreadingHTTPServer):
        address_family = socket.AF_INET6

    srv = S6((a.host, a.port), H) if ":" in a.host else ThreadingHTTPServer((a.host, a.port), H)
    print(f"serving {dirs} on {a.host} port {a.port} /api/feed", flush=True)
    srv.serve_forever()


def print_watch(d, now=time.time):
    ev, age = load_watch(d, now)
    if age is None:
        print("watching: no watch list yet (book not running on the 12-09 code)")
        return
    stale = f"  ** {age:.0f} s old: book may not be running **" if age > WATCH_STALE_S else ""
    t0 = now() - age
    print(f"next settlements: {sum(1 for r in ev if r.get('clears', True))} clear the bar, "
          f"{sum(1 for r in ev if not r.get('clears', True))} under it (list {age:.0f} s old){stale}")
    for r in ev:
        mins = (r["T"] - t0) / 60
        dep = ""
        if r.get("walk_1k") is not None:
            dep = f"  $1k walk {r['walk_1k']:.3f}% flip $2k {r['flip_walk_2k'] if r.get('flip_walk_2k') is not None else float('nan'):.3f}%" \
                  f"  max ${r.get('cap_usd') or 0:,.0f}"
        print(f"  {time.strftime('%m-%d %H:%M', time.gmtime(r['T']))} UTC (in {mins:>5.0f} m)  {r['v']:<7} {r['sym']:<16} "
              f"f {r['f'] * 100:+.3f}% (bar {r.get('thr', 0):g}%"
              f"{'' if not r.get('fee') or r['fee'] <= fundxv.FEES.get(r['v'], 1) else ', fee ' + format(r['fee'] * 100, '.3f') + '%'})  "
              f"{'long' if r['side'] > 0 else 'short':<5} "
              f"enter {time.strftime('%H:%M:%S', time.gmtime(r['enter_at']))}  {r['status']}{dep}")


def cmd_report(a):
    print_watch(a.dir)
    rows, periods = load_history(a.dir)
    closes = with_paid(rows)
    if periods:
        prev = HISTORY_OF.get(os.path.basename(os.path.normpath(a.dir)), ())
        print(f"complete history: {' then '.join(periods)}"
              + (f" (earlier book(s): {', '.join(prev)})" if prev else "")
              + (f"; '{BACKFILL_PERIOD}' = recorder book reads, not paper fills" if BACKFILL_PERIOD in periods else ""))
        for p in periods:
            rs = [r for r in closes if r.get("period") == p]
            if rs:
                net = [r["net"] for r in rs]
                ret = sorted(r["ret_pct"] for r in rs)
                print(f"  {p:<11} n {len(rs):>4}  net ${sum(net):>9,.2f}  mean {sum(ret) / len(ret):+.3f}%  "
                      f"median {ret[len(ret) // 2]:+.3f}%  win {sum(1 for x in net if x > 0) / len(net) * 100:.0f}%  "
                      f"{time.strftime('%m-%d %H:%M', time.gmtime(rs[0]['t']))} .. "
                      f"{time.strftime('%m-%d %H:%M', time.gmtime(rs[-1]['t']))} UTC")
            else:
                print(f"  {p:<11} n    0")
    skips = [r for r in rows if r.get("k") == "skip"]
    old_mx = [r for r in closes if r.get("v") == "mexc" and r.get("usd") and r.get("fees") is not None
              and r["fees"] / (2 * r["usd"]) < 0.0005]
    if old_mx:
        fl = VENUE_FEE_FLOOR["mexc"]
        adj = sum(2 * fl * r["usd"] - r["fees"] for r in old_mx)
        print(f"NOTE: {len(old_mx)} MEXC closes booked the old 0.02% taker (MEXC charges ~{fl * 100:.2f}%, measured "
              f"12-28); at the real rate they net ${adj:,.2f} less (~{2 * (fl - 0.0002) * 100:.2f}% per round trip). "
              f"Rows left as booked.")
    fr = [r for r in rows if r.get("k") == "fund"]
    if fr:
        known = [r for r in fr if r.get("f_paid") is not None]
        print(f"paid funding known for {len(known)}/{len(fr)} settled trades: booked (predicted) "
              f"${sum(r['booked'] for r in fr):,.2f} -> paid ${sum(r['actual'] for r in fr):,.2f} "
              f"(adj ${sum(r['adj'] for r in fr):+,.2f}); missed snapshot {sum(1 for r in fr if r.get('missed'))}")
    print(f"{len(closes)} closed trades, {len(skips)} skips, "
          f"{sum(1 for r in rows if r.get('k') == 'error')} errors, {sum(1 for r in rows if r.get('k') == 'stop')} stops")
    by = {}
    for r in closes:
        by.setdefault(r["v"], []).append(r)
    for v, rs in sorted(by.items()) + ([("ALL", closes)] if closes else []):
        net = [r["net"] for r in rs]
        ret = sorted(r["ret_pct"] for r in rs)
        print(f"  {v:<7} n {len(rs):>4}  net ${sum(net):>9,.2f}  mean {sum(ret) / len(ret):+.3f}%  "
              f"median {ret[len(ret) // 2]:+.3f}%  win {sum(1 for x in net if x > 0) / len(net) * 100:.0f}%  "
              f"funding ${sum(r.get('funding') or 0 for r in rs):,.2f}  "
              f"run ${sum(r.get('run_pnl') or 0 for r in rs):,.2f}  fade ${sum(r.get('fade_pnl') or 0 for r in rs):,.2f}  "
              f"fees ${sum(r.get('fees') or 0 for r in rs):,.2f}")
    why = {}
    for r in skips:
        w = r["why"].split(" (")[0].split(" $")[0]
        why[w] = why.get(w, 0) + 1
    if why:
        print("skips:", ", ".join(f"{k} {n}" for k, n in sorted(why.items(), key=lambda x: -x[1])))
    late = [r["late_ms"] for r in rows if r.get("k") == "flip"]
    if late:
        late.sort()
        print(f"flip lateness after T: median {late[len(late) // 2]} ms, p90 {late[int(len(late) * 0.9)]} ms")


def split_instances(rows):
    """Give every trade instance its own id. A settlement entered again after a stop (pre-12-09 bug) reused the id:
    rows after the 2nd/3rd enter of an id are renamed id#2, id#3 (fund rows follow the instance that flipped)."""
    n, cur, flipped, out = {}, {}, {}, []
    for r in rows:
        i = r.get("id")
        if i is None or r.get("k") not in ONCE + ("stop",):
            out.append(r)
            continue
        if r["k"] == "enter":
            n[i] = n.get(i, 0) + 1
            cur[i] = i if n[i] == 1 else f"{i}#{n[i]}"
        new = flipped.get(i, cur.get(i, i)) if r["k"] == "fund" else cur.get(i, i)
        if r["k"] == "flip":
            flipped[i] = new
        out.append(r if new == i else {**r, "id": new})
    return out


def audit_rows(rows):
    """Per trade instance (split_instances) from the RAW log: duplicate rows and closes whose net doesn't match the
    trade rebuilt from its enter / first flip / first close. -> (dups {id: {k: n}}, fixes {id: close row}, by)."""
    rows = split_instances(rows)
    by = {}
    for r in rows:
        if r.get("k") in ONCE and r.get("id") is not None:
            by.setdefault(r["id"], {}).setdefault(r["k"], []).append(r)
    dups, fixes = {}, {}
    for i, g in by.items():
        n = {k: len(v) for k, v in g.items() if len(v) > 1}
        if n:
            dups[i] = n
        if not g.get("enter") or not g.get("close"):
            continue
        e, c = g["enter"][0], g["close"][0]
        fee = fundxv.FEES.get(e["v"], 0.0)
        qty = e["qty"]
        if g.get("flip"):
            fl = g["flip"][0]
            run = e["side"] * qty * (fl["px"] - e["px"])
            funding = fl.get("funding") or 0.0
            fade = -e["side"] * qty * (c["px"] - fl["px"])
            fees = (e.get("fees") or 0.0) + fl.get("fee", 2 * qty * fl["px"] * fee) + qty * c["px"] * fee
        else:
            run, funding = None, 0.0
            if e.get("leg") == "fade":
                fade = e["side"] * qty * (c["px"] - e["px"])
            else:       # closed from the run leg (stop / no flip)
                run, fade = e["side"] * qty * (c["px"] - e["px"]), None
            fees = (e.get("fees") or 0.0) + qty * c["px"] * fee
        net = (run or 0.0) + funding + (fade or 0.0) - fees
        if len(g.get("flip", [])) > 1 and abs(net - (c.get("net") or 0.0)) > 0.05:
            fixes[i] = {**c, "net": net, "ret_pct": net / c["usd"] * 100 if c.get("usd") else 0.0, "run_pnl": run,
                        "funding": funding, "fade_pnl": fade, "fees": fees, "net_logged": c.get("net"),
                        "fixed": "audit 12-09: rebuilt from enter / first flip / first close"}
    return dups, fixes, by


def cmd_audit(a):
    """Duplicate rows, re-entered settlements and mis-booked nets in one book (--dir). --raw FILE = audit the original
    log (e.g. a trades.jsonl.bak-* from an earlier --fix) plus every current row written after it. --fix (book
    stopped): back up trades.jsonl, split re-entries into their own ids, drop duplicate rows, replace mis-booked
    closes and recompute the paper equity per venue."""
    cur = load(a.dir, raw=True)
    if a.raw:
        base = []
        for ln in open(a.raw):
            try:
                base.append(json.loads(ln))
            except ValueError:
                pass
        last = max((r.get("t") or 0 for r in base), default=0)
        raw = base + [r for r in cur if (r.get("t") or 0) > last]
        print(f"raw log {a.raw} ({len(base)} rows) + {len(raw) - len(base)} newer rows from trades.jsonl")
    else:
        raw = cur
    dups, fixes, by = audit_rows(raw)
    split = sorted(i for i in by if "#" in i)
    print(f"{a.dir}: {len(raw)} rows, {len(by)} trades, {len(split)} re-entries split off, {len(dups)} with duplicate "
          f"rows, {len(fixes)} mis-booked")
    for r in [r for r in raw if r.get("k") == "start"][-6:]:
        print(f"  start {time.strftime('%m-%d %H:%M:%S', time.gmtime(r['t']))} UTC pid {r.get('pid', '?')}")
    for i in sorted(set(dups) | set(split)):
        print(f"  {i}: dups {dups.get(i, {})}")
        for k in ONCE:
            for r in by[i].get(k, []):
                print("    " + json.dumps({x: r.get(x) for x in ("t", "k", "why", "px", "qty", "side", "leg", "run_pnl",
                                                                 "funding", "fade_pnl", "fees", "fee", "net", "adj")
                                         if r.get(x) is not None}, separators=(",", ":")))
        if i in fixes:
            f = fixes[i]
            print(f"    -> logged net {f['net_logged']:+.2f}, rebuilt net {f['net']:+.2f} (run {f['run_pnl'] or 0:+.2f} "
                  f"funding {f['funding']:+.2f} fade {f['fade_pnl'] or 0:+.2f} fees {f['fees']:.2f})")
    if not a.fix:
        if dups or split:
            print("run with --fix after `trader.py end --dir ...` to correct the book")
        return
    if trader_procs().get("run:" + os.path.normpath(a.dir)):
        sys.exit("book is running: `trader.py end --dir ...` first")
    rows = dedupe(split_instances(raw))
    rows = [fixes.get(r.get("id"), r) if r.get("k") == "close" else r for r in rows]
    p = os.path.join(a.dir, "trades.jsonl")
    bak = p + time.strftime(".bak-%Y%m%d-%H%M%S", time.gmtime())
    os.replace(p, bak)
    with open(p, "w") as fh:
        for r in rows:
            fh.write(json.dumps(r, separators=(",", ":")) + "\n")
    starts = [r for r in rows if r.get("k") == "start"]
    start_eq = ((starts[-1].get("cfg") or {}).get("start_eq") if starts else None) or Cfg().start_eq
    sp = os.path.join(a.dir, "state.json")
    st = json.load(open(sp)) if os.path.exists(sp) else {}
    eq = {v: start_eq for v in (st.get("eq") or {v: 0 for v in VENUES})}
    for r in rows:
        if r.get("mode") == "LIVE" or r.get("k") not in ("close", "fund"):
            continue
        v = r.get("v")
        if v:
            eq[v] = eq.get(v, start_eq) + (r.get("net") if r["k"] == "close" else r.get("adj") or 0.0)
    for v in sorted(eq):
        print(f"  equity {v}: {(st.get('eq') or {}).get(v, start_eq):,.2f} -> {eq[v]:,.2f}")
    st["eq"] = eq
    json.dump(st, open(sp + ".tmp", "w"))
    os.replace(sp + ".tmp", sp)
    print(f"fixed: backup {bak}; restart the book with its usual run command")


REPLAY_LEADS = [(900, "-15m", 840), (300, "-5m", 240), (60, "-1m", 30), (10, "-10s", 1), (5, "-5s", 1), (3, "-3s", 0.5)]


def _live_lines(src):
    if src.startswith("http"):
        with urllib.request.urlopen(src, timeout=60) as r:
            for ln in r:
                yield ln.decode(errors="replace")
    else:
        with open(src) as fh:
            yield from fh


def replay_trades(rows, live_lines):
    """BOTH trades re-run with the run leg entered later, priced on the fundlive recorder's real book read at that lead
    (VWAP $2k, the recorder's smallest size) for the same venue / contract / settlement. Funding (paid), flip, fade and
    fees as booked. -> list of {trade fields, alt: {lab: net}}."""
    closes = {r["id"]: r for r in with_paid(rows)}
    flips = {r["id"]: r for r in rows if r.get("k") == "flip"}
    ents = {r["id"]: r for r in rows if r.get("k") == "enter" and r.get("leg") == "run"}
    ids = {i for i in ents if i in flips and i in closes}
    snaps = {}
    for ln in live_lines:
        if '"snap"' not in ln:
            continue
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if r.get("k") == "snap" and r.get("id") in ids and not r.get("err"):
            snaps.setdefault(r["id"], {})[r["o"]] = r
    out = []
    for i in sorted(ids, key=lambda x: ents[x]["T"]):
        e, fl, c = ents[i], flips[i], closes[i]
        d, qty, T = e["side"], e["qty"], e["T"]
        S = snaps.get(i, {})
        alt = {}
        for lead, lab, late in REPLAY_LEADS:
            r0 = S.get(-lead)
            if not r0 or r0["t"] > T - late:
                continue
            pa = fundlive.price(r0, d, 2000)
            if pa:
                alt[lab] = c["net"] - (fl.get("run_pnl") or 0.0) + d * qty * (fl["px"] - pa)
        out.append({"id": i, "v": e["v"], "sym": e["sym"], "T": T, "f": c.get("f_paid") or e["f"], "net": c["net"],
                    "run": fl.get("run_pnl") or 0.0, "funding": c.get("funding") or 0.0, "alt": alt, "reads": len(S)})
    return out


def cmd_backfill(a):
    """Write DIR/backfill.jsonl: the book's rule on recorder settlements before its paper history starts."""
    rows = load(a.dir)
    starts = [r for r in rows if r.get("k") == "start"]
    cfg = (starts[-1].get("cfg") if starts else {}) or {}
    if cfg.get("mode") != "fade":
        sys.exit("backfill is for fade books only (BOTH has the replay command)")
    hist = [r for r in load_history(a.dir)[0] if r.get("period") != BACKFILL_PERIOD and r.get("t")]
    before = min(r["t"] for r in hist) if hist else time.time()
    out = backfill_rows(cfg, _live_lines(a.live), before)
    p = os.path.join(a.dir, BACKFILL_FILE)
    with open(p + ".tmp", "w") as fh:
        for r in out:
            fh.write(json.dumps(r) + "\n")
    os.replace(p + ".tmp", p)
    cl = [r for r in out if r["k"] == "close"]
    net = sum(r["net"] for r in cl)
    print(f"{a.dir}: exit +{cfg.get('exit_s')} s, |f| >= {cfg.get('thr')}%, ${cfg.get('max_notional')}/trade; "
          f"recorder settlements before {time.strftime('%m-%d %H:%M', time.gmtime(before))} UTC -> {len(cl)} trades, "
          f"net ${net:,.2f}" + (f", mean {sum(r['ret_pct'] for r in cl) / len(cl):+.3f}%, "
                                 f"win {sum(1 for r in cl if r['net'] > 0) / len(cl) * 100:.0f}%" if cl else ""))
    for r in cl:
        print(f"  {r['v']:<7} {r['sym']:<16} {time.strftime('%m-%d %H:%M', time.gmtime(r['t']))}  net ${r['net']:+8.2f}  {r['ret_pct']:+.2f}%")
    print(f"wrote {p} ({len(out)} rows)")


def cmd_replay(a):
    """What BOTH would have made with a later run-leg entry (needs the fundlive recorder's live.jsonl: --live path/url)."""
    res = replay_trades(load(a.dir), _live_lines(a.live))
    labs = [lab for _, lab, _ in REPLAY_LEADS]
    print(f"{len(res)} BOTH trades in {a.dir}; {sum(1 for r in res if r['reads'])} matched in the recorder. "
          "Late entry priced on the recorder's real book at that lead ($2k VWAP); funding (paid), flip, fade, fees as booked.")
    print(f"{'T (UTC)':<12} {'venue':<7} {'contract':<14} {'f %':>7} {'actual':>8} {'run':>8}  " +
          "  ".join(f"{x:>7}" for x in labs))
    for r in res:
        print(f"{time.strftime('%m-%d %H:%M', time.gmtime(r['T'])):<12} {r['v']:<7} {r['sym'][:14]:<14} {r['f'] * 100:>+7.3f} "
              f"{r['net']:>+8.2f} {r['run']:>+8.2f}  " +
              "  ".join(f"{r['alt'][x]:>+7.2f}" if x in r["alt"] else f"{'-':>7}" for x in labs))
    print("\ntotals per entry lead, over the trades that have a recorder read at that lead (actual = same trades as booked):")
    for x in labs:
        rs = [r for r in res if x in r["alt"]]
        if rs:
            n_alt = [r["alt"][x] for r in rs]
            print(f"  {x:>5}  n {len(rs):>3}  actual ${sum(r['net'] for r in rs):>+8.2f}  -> ${sum(n_alt):>+8.2f}  "
                  f"(win {sum(1 for v in n_alt if v > 0) / len(rs) * 100:.0f}%)")
    print("caveat: at -10/-5/-3 s the funding is kept as paid; Bybit (+-5 s) and MEXC (up to 15 s) may not count a position "
          "opened that late, so those rows are the best case.")


def cmd_status(a):
    """State of the book in --dir. `mode` is the RUNNING book's mode, read from its last start row (12-10: status used
    the caller's env, so a live book showed DRY when status ran without DRIFT_LIVE_CONFIRM)."""
    st = json.load(open(os.path.join(a.dir, "state.json"))) if os.path.exists(os.path.join(a.dir, "state.json")) else {}
    start = next((r for r in reversed(load(a.dir)) if r.get("k") == "start"), None)
    mode = start.get("mode") if start else ("LIVE" if Cfg().real else "DRY")
    since = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(start["t"])) if start and start.get("t") else None
    today = time.strftime("%Y-%m-%d", time.gmtime())
    day = st.get("day") or {}
    note = None
    if day.get("d") and day["d"] != today:
        note = f"day record is {day['d']}: it rolls to {today} at the first entry check of the new UTC day"
    rows = load(a.dir)
    lp, dp = ledger(rows, day.get("d"))
    if mode == "LIVE":
        st.pop("eq", None)       # paper equity placeholders: a live book sizes from the venue's real equity
    st["live_pnl"] = {v: round(x, 4) for v, x in lp.items()} or st.get("live_pnl")
    st["live_pnl_total"] = round(sum(lp.values()), 4) if lp else None
    if day.get("d"):
        st["day"] = {**day, "pnl": round(dp, 4)}
        pct = float(((start or {}).get("cfg") or {}).get("day_loss_pct") or 10)
        st["day_halted"] = bool(day.get("start")) and day.get("d") == today and dp < -pct / 100 * day["start"]
    scfg = (start or {}).get("cfg") or {}
    rule = {k: scfg[k] for k in ("lev", "size_x", "side", "dir", "thr", "hourly_thr", "min_interval_h", "venues",
                                 "exit_s", "stop_pct", "max_notional", "day_loss_pct", "tp_pct") if k in scfg}
    print(json.dumps({"mode": mode, "mode_from": f"last start row {since}" if since else "this shell's env (no start row)",
                      "killed": os.path.exists(os.path.join(a.dir, "KILL")), **({"rule": rule} if rule else {}), **st,
                      **({"day_note": note} if note else {})}, indent=1))


def cmd_stop(a):
    os.makedirs(a.dir, exist_ok=True)
    open(os.path.join(a.dir, "KILL"), "w").write(time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()))
    print("KILL set: no new trades. Open trades still flip/close on schedule; `flatten` closes them now.")


def cmd_resume(a):
    p = os.path.join(a.dir, "KILL")
    if os.path.exists(p):
        os.remove(p)
    print("KILL cleared")


def cmd_reset_day(a):
    """12-12 (Jerome): clear today's day-loss halt. Appends a day_reset row to trades.jsonl, so today's closes before it
    leave the day P&L (live P&L keeps them). The running book reads it on its next start: run `restart` after this."""
    t = time.time()
    row = {"k": "day_reset", "t": t, "by": "hand"}
    if a.start is not None:
        row["start"] = float(a.start)
    with open(os.path.join(a.dir, "trades.jsonl"), "a") as fh:
        fh.write(json.dumps(row, separators=(",", ":")) + "\n")
    st = f"day start set to {a.start:,.2f}" if a.start is not None else "day start re-read from the venues at the next entry check"
    print(f"day_reset written {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(t))}, {st}: "
          "restart the book so the running process drops the halt")


def cmd_flatten(a):
    cmd_stop(a)
    open(os.path.join(a.dir, "FLATTEN"), "w").write("1")
    print("FLATTEN requested: the running trader closes every open position within a second.")


def cmd_mexc_probe(a):
    """Order-permission probe on MEXC futures: places ONE unfillable post-only limit (50% under market, minimum size)
    and cancels it at once. Needs MEXC_DRIFT_KEY/_SECRET. Never runs from `run`."""
    force_ipv4()
    key, sec = os.environ.get("MEXC_DRIFT_KEY", ""), os.environ.get("MEXC_DRIFT_SECRET", "")
    if not key or not sec:
        print("MEXC_DRIFT_KEY / MEXC_DRIFT_SECRET not set")
        return
    for step, res in MexcRead(key, sec).probe_order(a.symbol or "DOGE_USDT"):
        print(f"{step}: {json.dumps(res)}")


# ---------------------------------------------------------------- MEXC funding-timing test (12-27)
FT_DELAYS = "-30,1,5,10,20"


def ft_pick(tickers, settle_of, now, n, usd, min_turn=2e6, lead_s=180, top=40):
    """Coins for the funding-timing test: the earliest settlement T >= now + lead_s shared by the most-|f| liquid
    coins, top n by |f| whose minimum order fits in usd. tickers = MEXC contract/ticker rows; settle_of(sym) ->
    (nextSettleTime s, collectCycle h, minimum order USD) or None. -> (T, [(sym, f, cycle, min_usd)])."""
    rows = [t for t in tickers if str(t.get("symbol", "")).endswith("_USDT") and _f(t.get("amount24")) >= min_turn]
    rows.sort(key=lambda t: -abs(_f(t.get("fundingRate"))))
    by_t = {}
    for t in rows[:top]:
        s = settle_of(t["symbol"])
        if not s or s[0] < now + lead_s or s[2] is None or s[2] > usd:
            continue
        by_t.setdefault(s[0], []).append((t["symbol"], _f(t.get("fundingRate")), s[1], s[2]))
    if not by_t:
        return None, []
    # most coins first, then the earliest
    T = sorted(by_t, key=lambda k: (-min(len(by_t[k]), n), k))[0]
    return T, sorted(by_t[T], key=lambda x: -abs(x[1]))[:n]


def cmd_mexc_fundtest(a):
    """REAL MONEY, tiny: does MEXC charge funding on a short opened AFTER the settlement time? Opens one ~$usd SHORT on
    a different coin at each delay (default -30 s = control, inside the snapshot for sure, then +1/+5/+10/+20 s) around
    one shared settlement T, closes them all at T+60 s, then reads MEXC's funding_records for each. Dry (plan only)
    unless DRIFT_LIVE_CONFIRM is set on the command. Results -> /data/drift/mexc_fundtest-<T>.json."""
    key, sec = os.environ.get("MEXC_DRIFT_KEY", ""), os.environ.get("MEXC_DRIFT_SECRET", "")
    if not key or not sec:
        print("MEXC_DRIFT_KEY / MEXC_DRIFT_SECRET not set")
        return
    real = os.environ.get("DRIFT_LIVE_CONFIRM") == LIVE_CONFIRM
    delays = [float(x) for x in (a.delays or FT_DELAYS).split(",") if x.strip()]
    usd = a.usd
    ex = MexcExec(key, sec, None, 1)
    B = MexcRead.B
    _c, pg = http_json("GET", f"{B}/api/v1/contract/ping")
    srv = _f((pg or {}).get("data")) / 1000
    off = srv - time.time() if srv > 0 else 0.0
    now = lambda: time.time() + off          # noqa: E731  (MEXC server clock)
    print(f"server clock offset {off * 1000:+.0f} ms")

    def settle_of(sym):
        d = (fundlive.get(f"{B}/api/v1/contract/funding_rate/{sym}") or {}).get("data") or {}
        nst = _f(d.get("nextSettleTime")) / 1000
        try:
            cs, mn, vu, pu, api, fee = ex.spec(sym)
        except LiveError:
            return None
        if api is False:
            return None
        _c2, tk = http_json("GET", f"{B}/api/v1/contract/ticker?symbol={sym}")
        px = _f(((tk or {}).get("data") or {}).get("lastPrice"))
        return (nst, _f(d.get("collectCycle")), mn * cs * px if px else None) if nst else None

    if a.symbol:
        T, picks = None, []
        for sym in a.symbol.split(","):
            s = settle_of(sym.strip())
            if s:
                T = T or s[0]
                if s[0] == T:
                    picks.append((sym.strip(), 0.0, s[1], s[2]))
    else:
        _c, tk = http_json("GET", f"{B}/api/v1/contract/ticker")
        T, picks = ft_pick((tk or {}).get("data") or [], settle_of, now(), len(delays), usd)
    if not T or not picks:
        print("no settlement with coins that fit; try later or --symbol A_USDT,B_USDT")
        return
    plan = list(zip(delays, picks))
    print(f"settlement T {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(T))} UTC (in {T - now():.0f} s); "
          f"{len(plan)} of {len(delays)} delays have a coin")
    for d, (sym, f, cyc, mu) in plan:
        print(f"  T{d:+g}s  SHORT ~${usd:g}  {sym:<16} f {f * 100:+.4f}%  cycle {cyc:g}h  min order ${mu:.2f}")
    try:
        print(f"position mode {ex.pos_mode()} (1 hedge, 2 one-way); equity ${ex.equity():.2f}, "
              f"available ${ex.available():.2f}")
    except LiveError as e:
        print(f"account read failed: {e}")
        return
    if not real:
        print("DRY: plan only. Add DRIFT_LIVE_CONFIRM on the command to place the orders.")
        return
    for _d, (sym, *_r) in plan:
        if abs(ex.position(sym)) > 0:
            print(f"ABORT: a position is already open on {sym}")
            return
    if ex.available() < usd * len(plan) * 1.3:
        print("ABORT: not enough available margin for the test at 1x")
        return
    res = []
    for d, (sym, f, cyc, mu) in sorted(plan, key=lambda x: x[0]):
        wait = T + d - now()
        if wait > 0:
            time.sleep(wait)
        bk = None
        _c, tk = http_json("GET", f"{B}/api/v1/contract/ticker?symbol={sym}")
        x = (tk or {}).get("data") or {}
        bid, ask = _f(x.get("bid1")), _f(x.get("ask1"))
        if bid > 0 and ask > 0:
            bk = [[(bid, 1e12)], [(ask, 1e12)]]
        sent = now()
        try:
            o = ex.market(sym, -1, max(usd, (mu or 0) * 1.01), bk=bk)
            r = {"delay": d, "sym": sym, "f": f, "sent_ms": round((sent - T) * 1000), "px": o["px"], "qty": o["qty"],
                 "fee_open": o["fee"], "ex_ms": round((o["t_ex"] - T) * 1000) if o.get("t_ex") else None}
        except Exception as e:  # noqa: BLE001
            r = {"delay": d, "sym": sym, "f": f, "sent_ms": round((sent - T) * 1000), "error": str(e)[:200]}
        print(f"open T{d:+g}s {sym}: {r}")
        res.append(r)
    wait = T + a.close_s - now()
    if wait > 0:
        time.sleep(wait)
    for r in res:
        if r.get("qty"):
            try:
                c = ex.market(r["sym"], 1, 0, qty=r["qty"], reduce=True, bk=ex.book(r["sym"]))
                r.update({"px_close": c["px"], "fee_close": c["fee"],
                          "pnl": -(c["px"] - r["px"]) * r["qty"] - r["fee_open"] - c["fee"],
                          "fee_rate": (r["fee_open"] + c["fee"]) / (2 * r["px"] * r["qty"]) if r["px"] else None})
            except Exception as e:  # noqa: BLE001
                r["close_error"] = str(e)[:200]
            print(f"close {r['sym']}: px {r.get('px_close')} pnl {r.get('pnl')} fee rate {r.get('fee_rate')}"
                  f"{'  ERROR ' + r['close_error'] if r.get('close_error') else ''}")
    deadline = T + 330
    while True:
        time.sleep(max(0.0, min(30.0, T + 90 - now())) or 30)
        pend = 0
        for r in res:
            if not r.get("qty"):
                continue
            try:
                vf, rows = ex.funding_between(r["sym"], -1, T - 5, T + 5)
                r["funding"], r["funding_rows"] = vf, rows
            except Exception as e:  # noqa: BLE001
                r["funding_err"] = str(e)[:160]
            pend += 0 if r.get("funding_rows") else 1
        ctl = [r for r in res if r["delay"] < 0 and r.get("qty")]
        if (ctl and all(r.get("funding_rows") for r in ctl) and now() > T + 150) or now() > deadline or pend == 0:
            break
    print("\nRESULT (funding booked on our short at settlement T)")
    for r in res:
        if r.get("error"):
            print(f"  T{r['delay']:+g}s {r['sym']:<16} order failed: {r['error']}")
            continue
        fr = r.get("funding_rows") or []
        verdict = ("CHARGED/PAID" if r.get("funding", 0) < 0 else "RECEIVED") if fr else "none"
        print(f"  T{r['delay']:+g}s {r['sym']:<16} sent {r['sent_ms']:+d} ms, filled {r.get('ex_ms')} ms after T: "
              f"funding {verdict} {r.get('funding', 0):+.6f} USDT ({len(fr)} record(s), raw "
              f"{[x.get('funding') for x in fr]}, rate {[x.get('rate') for x in fr]})  round trip {r.get('pnl')}")
        for k in ("funding_err", "close_error"):
            if r.get(k):
                print(f"      {k}: {r[k]}")
    left = []
    for r in res:
        try:
            if abs(ex.position(r["sym"])) > 0:
                left.append(r["sym"])
        except LiveError:
            left.append(r["sym"] + "?")
    print(f"positions left open: {left or 'none'}")
    ctl = [r for r in res if r["delay"] < 0 and r.get("qty")]
    if ctl and not any(r.get("funding_rows") for r in ctl):
        print("WARNING: the control (opened before T) shows no funding record: the read-back did not work, "
              "so 'none' on the later delays means nothing")
    out = os.path.join(a.dir if os.path.isdir(a.dir) else "/tmp", f"mexc_fundtest-{int(T)}.json")
    with open(out + ".tmp", "w") as fh:
        json.dump({"T": T, "usd": usd, "off_ms": off * 1000, "rows": res}, fh)
    os.replace(out + ".tmp", out)
    print(f"saved {out}")


def cmd_bybit_probe(a):
    """12-10 Bybit order-permission probe (BybitExec.probe_order): margin mode, equity, ONE unfillable post-only limit
    buy cancelled at once. Changes no settings. Needs BYBIT_DRIFT_KEY/_SECRET."""
    force_ipv4()
    e = os.environ
    if not (e.get("BYBIT_DRIFT_KEY") and e.get("BYBIT_DRIFT_SECRET")):
        print("BYBIT_DRIFT_KEY / BYBIT_DRIFT_SECRET not set")
        return
    ex = BybitExec(e["BYBIT_DRIFT_KEY"], e["BYBIT_DRIFT_SECRET"], None, 3)
    for step, res in ex.probe_order(a.symbol or "DOGEUSDT"):
        print(f"{step}: {json.dumps(res)}")


def cmd_bybit_fills(a):
    """12-10 read-only: Bybit fee rate + recent executions + open position for one symbol (Jerome: SAPIEN paid ~2x the
    fees of LA/UMA). Prints each fill (time, side, qty, price, fee, fee rate, maker/taker, order link id)."""
    force_ipv4()
    e = os.environ
    if not (e.get("BYBIT_DRIFT_KEY") and e.get("BYBIT_DRIFT_SECRET")):
        print("BYBIT_DRIFT_KEY / BYBIT_DRIFT_SECRET not set")
        return
    ex = BybitExec(e["BYBIT_DRIFT_KEY"], e["BYBIT_DRIFT_SECRET"], None, 3)
    sym = a.symbol or "SAPIENUSDT"
    for path, q in (("/v5/account/fee-rate", {"category": "linear", "symbol": sym}),
                    ("/v5/position/list", {"category": "linear", "symbol": sym})):
        try:
            print(path, json.dumps((ex._req("GET", path, q).get("list") or [])[:3]))
        except LiveError as e2:
            print(path, "ERROR", e2)
    try:
        rows = ex._req("GET", "/v5/execution/list", {"category": "linear", "symbol": sym, "limit": 50}).get("list") or []
    except LiveError as e2:
        print("/v5/execution/list ERROR", e2)
        return
    for r in reversed(rows):
        t = time.strftime("%m-%d %H:%M:%S", time.gmtime(_f(r.get("execTime")) / 1000))
        print(f"{t}.{int(_f(r.get('execTime'))) % 1000:03d}  {r.get('side'):4s} qty {r.get('execQty'):>10s} "
              f"px {r.get('execPrice'):>12s}  fee {r.get('execFee'):>8s} rate {r.get('feeRate')} "
              f"{'maker' if r.get('isMaker') else 'taker'}  {r.get('execType')}  link {r.get('orderLinkId')}")


def bitget_history(ex, days=14):
    """Bitget closed-position history (newest first): openAvgPrice, closeAvgPrice, pnl, netProfit, fees, ctime/utime."""
    out, end = [], None
    t1 = int(time.time() * 1000)
    for _ in range(10):
        q = {"productType": ex.PT, "limit": 100, "startTime": t1 - days * 86400000, "endTime": t1}
        if end:
            q["idLessThan"] = end
        d = ex._req("GET", "/api/v2/mix/position/history-position", q) or {}
        rows = d.get("list") or []
        out += rows
        end = d.get("endId")
        if len(rows) < 100 or not end:
            break
    return out


def recon_rows(rows, hist, slack_s=180):
    """Match each LIVE Bitget close in a book to Bitget's position history (same symbol, close time within slack).
    -> list of (enter row, close row, history row or None)."""
    ent = {r["id"]: r for r in rows if r.get("k") == "enter" and r.get("id")}
    out, used = [], set()
    for c in rows:
        if c.get("k") != "close" or c.get("v") != "bitget" or c.get("mode") != "LIVE" or c.get("id") not in ent:
            continue
        best = None
        for i, h in enumerate(hist):
            if i in used or h.get("symbol") != c.get("sym"):
                continue
            dt = abs(_f(h.get("utime")) / 1000 - c.get("t", 0))
            if dt <= slack_s and (best is None or dt < best[0]):
                best = (dt, i)
        if best:
            used.add(best[1])
        out.append((ent[c["id"]], c, hist[best[1]] if best else None))
    return out


def cmd_bitget_recon(a):
    """12-17 (Jerome: live Bitget P&L differs from Bitget's): each LIVE Bitget trade in --dir vs Bitget's position
    history: entry/exit price, closing profit, fees, net. Read-only unless --apply: then (book stopped or not; the file
    is rewritten via temp + replace, rows appended since are kept, backup trades.jsonl.bak-recon-<t>) each matched
    enter row gets px = openAvgPrice and its close row px = closeAvgPrice, fade_pnl = Bitget pnl, fees = open + close
    fee, net = netProfit, funding = Bitget totalFunding (negative = paid), ret_pct, recon true, old values under 'was'.
    12-17: also prints Bitget fees, FUNDING, the residual netProfit - (pnl + fees + funding), the position open time
    minus the settlement T, and Bitget size / book qty; '*' rows are listed with the reason. Restart the book after --apply so live_pnl and the
    day P&L are rebuilt from the corrected rows."""
    force_ipv4()
    e = os.environ
    if not (e.get("BITGET_DRIFT_KEY") and e.get("BITGET_DRIFT_SECRET") and e.get("BITGET_DRIFT_PASSPHRASE")):
        print("BITGET_DRIFT_KEY / _SECRET / _PASSPHRASE not set")
        return
    ex = BitgetRead(e["BITGET_DRIFT_KEY"], e["BITGET_DRIFT_SECRET"], e["BITGET_DRIFT_PASSPHRASE"])
    ex.PT = "USDT-FUTURES"
    ex._req = lambda m, path, q: ex._get(path + "?" + urllib.parse.urlencode(q))
    hist = bitget_history(ex, a.days)
    p = os.path.join(a.dir, "trades.jsonl")
    lines = open(p).read().splitlines()
    rows = []
    for ln in lines:
        try:
            rows.append(json.loads(ln))
        except ValueError:
            rows.append({})
    orig = list(lines)
    m = recon_rows(rows, hist)
    tb = tv = 0.0
    print(f"{'closed UTC':<12}{'symbol':<12}{'book in':>12}{'bitget in':>12}{'book out':>12}{'bitget out':>12}"
          f"{'book move':>10}{'bg move':>10}{'book net':>10}{'bg net':>10}{'bg fees':>9}{'bg fund':>9}{'resid':>8}"
          f"{'open+s':>8}{'size':>7}")
    fixes, flag = [], []
    tf = tfee = tres = 0.0
    for en, c, h in m:
        t = time.strftime("%m-%d %H:%M", time.gmtime(c.get("t", 0)))
        if not h:
            print(f"{t:<12}{c['sym']:<12}  no Bitget history row within 180 s")
            continue
        bnet, hnet = _f(c.get("net")), _f(h.get("netProfit"))
        tb, tv = tb + bnet, tv + hnet
        fee = _f(h.get("openFee")) + _f(h.get("closeFee"))       # Bitget: fees negative
        fund = _f(h.get("totalFunding"))                          # Bitget: negative = we paid
        resid = hnet - (_f(h.get("pnl")) + fee + fund)            # what pnl + fees + funding do not explain
        tf, tfee, tres = tf + fund, tfee + fee, tres + resid
        try:
            T = int(str(c["id"]).split("|")[2].split("#")[0])
            late = f"{_f(h.get('ctime')) / 1000 - T:>+8.1f}" if h.get("ctime") else f"{'':>8}"
        except (IndexError, ValueError):
            late = f"{'':>8}"
        q = _f(en.get("qty"))
        hq = _f(h.get("openTotalPos"))
        size = hq / q if q and hq else 0.0
        mark = abs(fund) >= 0.05 or abs(resid) >= 0.05 or (size and abs(size - 1) > 0.02)
        print(f"{t:<12}{c['sym']:<12}{_f(en.get('px')):>12.6g}{_f(h.get('openAvgPrice')):>12.6g}{_f(c.get('px')):>12.6g}"
              f"{_f(h.get('closeAvgPrice')):>12.6g}{_f(c.get('fade_pnl') if c.get('fade_pnl') is not None else c.get('run_pnl')):>+10.2f}"
              f"{_f(h.get('pnl')):>+10.2f}{bnet:>+10.2f}{hnet:>+10.2f}{fee:>+9.2f}{fund:>+9.2f}{resid:>+8.2f}{late}"
              f"{size:>7.2f}{' *' if mark else ''}")
        if mark:
            flag.append((t, c["sym"], fund, resid, size))
        if c.get("recon"):
            continue
        fixes.append((en, c, h))
    print(f"total book net {tb:+.2f}  bitget net {tv:+.2f}  diff {tv - tb:+.2f}  ({len(m)} trades, {len(fixes)} to fix)")
    print(f"bitget fees {tfee:+.2f}  bitget FUNDING {tf:+.2f}  unexplained {tres:+.2f}  "
          f"(open+s = Bitget position open time minus the settlement T; size = Bitget open size / book qty)")
    if flag:
        print(f"* {len(flag)} trades with Bitget funding, an unexplained net or a size mismatch:")
        for t, sym, fund, resid, size in flag:
            why = []
            if abs(fund) >= 0.05:
                why.append(f"funding {fund:+.2f} ({'paid' if fund < 0 else 'received'})")
            if abs(resid) >= 0.05:
                why.append(f"unexplained {resid:+.2f}")
            if size and abs(size - 1) > 0.02:
                why.append(f"Bitget size {size:.2f}x the book's (merged / partial row?)")
            print(f"  {t} {sym}: " + ", ".join(why))
    if not a.apply or not fixes:
        if fixes:
            print("DRY RUN (add --apply to write the Bitget numbers into the book)")
        return
    idx = {id(r): i for i, r in enumerate(rows)}
    for en, c, h in fixes:
        en2 = dict(en, px=_f(h.get("openAvgPrice")), recon=True, was={"px": en.get("px")})
        fees = abs(_f(h.get("openFee"))) + abs(_f(h.get("closeFee")))
        net = _f(h.get("netProfit"))
        c2 = dict(c, px=_f(h.get("closeAvgPrice")), fade_pnl=_f(h.get("pnl")), fees=fees, net=net,
                  funding=_f(h.get("totalFunding")),
                  ret_pct=net / c["usd"] * 100 if c.get("usd") else c.get("ret_pct"), recon=True,
                  was={k: c.get(k) for k in ("px", "fade_pnl", "fees", "net", "ret_pct", "funding")})
        lines[idx[id(en)]] = json.dumps(en2, separators=(",", ":"))
        lines[idx[id(c)]] = json.dumps(c2, separators=(",", ":"))
    bak = f"{p}.bak-recon-{int(time.time())}"
    shutil.copy2(p, bak)
    cur = open(p).read().splitlines()
    n0 = len(orig)
    if cur[:n0] != orig:
        sys.exit("ABORT: trades.jsonl changed above the read rows, nothing written")
    tmp = p + ".tmp"
    open(tmp, "w").write("\n".join(lines + cur[n0:]) + "\n")
    os.replace(tmp, p)
    print(f"written: {len(fixes)} trades corrected, backup {bak}. Restart the book to rebuild live_pnl / day P&L.")


def cmd_bitget_probe(a):
    """Order-permission probe on Bitget futures: ONE unfillable post-only limit buy (50% under market, minimum size),
    cancelled at once, then the open-order count. Changes no settings. Needs BITGET_DRIFT_KEY/_SECRET/_PASSPHRASE."""
    force_ipv4()
    e = os.environ
    if not (e.get("BITGET_DRIFT_KEY") and e.get("BITGET_DRIFT_SECRET") and e.get("BITGET_DRIFT_PASSPHRASE")):
        print("BITGET_DRIFT_KEY / BITGET_DRIFT_SECRET / BITGET_DRIFT_PASSPHRASE not set")
        return
    ex = BitgetExec(e["BITGET_DRIFT_KEY"], e["BITGET_DRIFT_SECRET"], e["BITGET_DRIFT_PASSPHRASE"], None, 3)
    for step, res in ex.probe_order(a.symbol or "DOGEUSDT"):
        print(f"{step}: {json.dumps(res)}")


def cmd_check(a):
    cfg = Cfg()
    feed = fundlive.Feed()
    print("mode:", "LIVE (confirm set)" if cfg.real else "DRY")
    print("setup:", feed.setup())
    code, d = http_json("GET", "https://api.ipify.org?format=json")
    print("egress IPv4:", d.get("ip"), f"(HTTP {code})")
    na = argparse.Namespace(min_turn=cfg.min_turn, thr=cfg.thr, venue_thr=cfg.venue_thr)
    for v in cfg.venues:
        t0 = time.time()
        try:
            c = feed.candidates(v, na)
            n = feed.last_n.get(v, 0)
            print(f"  {v:<7} public {'ok' if n else 'FAILED (0 perps read)'}: {n} perps, {len(c)} at |f| >= {cfg.thr_for(v)}% "
                  f"({(time.time() - t0) * 1000:.0f} ms)")
        except Exception as e:  # noqa: BLE001
            print(f"  {v:<7} public FAILED: {e}")
    for v, ex in {**read_execs(os.environ), **live_execs(os.environ, feed, cfg.lev)}.items():
        if v not in cfg.venues:
            continue
        try:
            acct = ex.account()
            print(f"  {v:<7} signed ok: equity ${ex.equity():,.2f}, marginMode {acct.get('marginMode')}, "
                  f"unifiedMarginStatus {acct.get('unifiedMarginStatus')}")
        except Exception as e:  # noqa: BLE001
            print(f"  {v:<7} signed FAILED: {e}")
    print("check done")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["run", "status", "report", "stop", "resume", "reset-day", "flatten", "check", "mexc-probe", "mexc-fundtest", "bitget-probe", "bybit-probe", "bybit-fills", "bitget-recon", "serve", "books", "end", "restart", "audit", "replay", "backfill"])
    ap.add_argument("--dirs", default="/data/drift_live,/data/drift_live_paper,/data/drift,/data/drift_both10s,/data/drift_fade1,/data/drift_fade2,/data/drift_fade15", help="serve/books: book dirs")
    ap.add_argument("--port", type=int, default=8090, help="serve: port")
    ap.add_argument("--host", default="::", help="serve: bind address (:: = Fly private network)")
    ap.add_argument("--symbol", default=None, help="mexc-probe / bitget-probe contract (DOGE_USDT / DOGEUSDT)")
    ap.add_argument("--dir", default="/data/drift")
    ap.add_argument("--delays", default=None, help="mexc-fundtest: entry delays in s after T (default -30,1,5,10,20)")
    ap.add_argument("--usd", type=float, default=6.0, help="mexc-fundtest: notional per test short")
    ap.add_argument("--close-s", dest="close_s", type=float, default=60.0, help="mexc-fundtest: close all at T + this")
    ap.add_argument("--hours", type=float, default=1e9)
    ap.add_argument("--days", type=int, default=14, help="bitget-recon: history window")
    ap.add_argument("--apply", action="store_true", help="bitget-recon: write the corrections")
    ap.add_argument("--live", default="/tmp/fl/live.jsonl", help="replay: fundlive live.jsonl path or http url")
    ap.add_argument("--raw", default=None, help="audit: original log to audit (a trades.jsonl.bak-* file)")
    ap.add_argument("--start", type=float, default=None, help="reset-day: today's start equity (else re-read from venues)")
    ap.add_argument("--fix", action="store_true", help="audit: correct the book (book stopped)")
    a = ap.parse_args(argv)
    if a.cmd not in ("serve", "replay", "backfill"):     # serve binds [::] and replay reads the recorder over Fly private net (IPv6); trading stays IPv4
        force_ipv4()
    if a.cmd == "run":
        import fcntl
        os.makedirs(a.dir, exist_ok=True)
        lockf = open(os.path.join(a.dir, "run.lock"), "w")
        try:        # one run process per book dir (two would each trade and both write state.json / trades.jsonl)
            fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit(f"{a.dir}: another run process holds run.lock; `trader.py end --dir {a.dir}` first")
        Trader(Cfg(), a.dir).run(a.hours)
    else:
        globals()["cmd_" + a.cmd.replace("-", "_")](a)


if __name__ == "__main__":
    main()
