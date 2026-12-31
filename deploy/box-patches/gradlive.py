#!/usr/bin/env python3
"""gradlive.py (12-18, Jerome: "add a curves, watching and live section to the dashboard a la dexscreener where we can
see all of the relevant information to us as well as live stats on open trades"; all on one screen, only the curves
the sniper tracks, every column, refresh like dexscreener, no candles, recent completions, phone first).

Every TICK_S (1 s) it builds one snapshot and POSTs it to supermeme /api/boxgrad/live (Dip book token), which pushes
it to the Grad sniper tab's 'Live' card:

  curves       the curves grad_arm.py watches (its grad-watched.txt: < ~10.8 SOL from completion, pushed in the last
               30 min), each read every tick in one getMultipleAccounts: SOL left to complete (constant product +
               1.25% fee est, as grad_arm), progress, real SOL, SOL at completion, price + market cap (SOL and USD),
               price change 1 / 5 min, buys / sells and volume 1 / 5 min, seconds since the last trade, a 10-minute
               real-SOL sparkline, and the sniper's own labels (fires at <= GRAD_COMPLETE_MAX_SOL, prepped within
               GRAD_PREP_SOL, skipped under GRAD_MIN_CURVE_SOL at completion). Trades are counted from reserve changes
               between 1 s reads (several trades inside one second count as one: approximate, labelled on the page).
               Every 30 s per curve: top holders (getTokenLargestAccounts: top 1 / top 10 % of supply without the
               curve's own account, dev % = creator's token account); every 120 s: holder count (getProgramAccounts on
               the mint, balance > 0). Name / symbol once per mint (Helius getAsset).
  open         open trades = a pump token balance in the sniper wallet (--wallet, public address). Cost = SOL the
               wallet paid in the tx that opened that token account (token-account rent taken out: it comes back on
               close). Value: on the open curve = sell back on the curve (1.25% est); curve complete, no pool yet =
               frozen, shown at the last curve price; pool live = bag sold into the pool's reserves + boost at the
               pool fee of our past sells (median from grad-marks.jsonl, else 1.25% est). P&L SOL / %, seconds since our
               buy and since the pool appeared, pool reserves, last pool trades (from vault changes), a P&L sparkline
               and the sniper's log lines for that mint.
  completions  watched curves seen completing, then the pool appearing (lag), kept in grad-completions.jsonl (so a
               restart keeps them); the page joins them with the sniper's trigger / trade rows.

READ-ONLY: never sends a tx, never touches grad_arm.py, its files or its process (reads /proc for its settings, names
with KEY / SECRET / TOKEN / URL / RPC / PASS skipped). One copy (flock /tmp/gradlive.lock), niced. RPC = Helius from
the env (HELIUS_API_KEY, else HELIUS_MAIN_KEY; the key never printed). Calls per method are counted and printed every
minute so the credit use can be checked.

    cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; nohup ~/sv/bin/python -u gradlive.py run > gradlive.log 2>&1 & echo started
    ~/sv/bin/python -u gradlive.py once [--wallet ADDR]    # one snapshot printed (no POST), exits
(--wallet defaults to the running gradship.py's --wallet)
"""
import collections
import fcntl
import glob
import http.client
import json
import os
import statistics
import sys
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(HERE, "..", "..")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
try:  # box-flat
    import creation_probe as cp  # type: ignore
    import grad_crank as gc  # type: ignore
except ImportError:  # pragma: no cover - repo
    from tradingbot import creation_probe as cp  # type: ignore
    from tradingbot import grad_crank as gc  # type: ignore

TICK_S = float(os.environ.get("GL_TICK_S", "1.0"))   # 12-26: curve list refresh
WALLET_IDLE_S = float(os.environ.get("GL_WALLET_IDLE_S", "3"))  #          # wallet token accounts read this often when idle (every tick with an open trade, a
                              # curve in fire range or a completion in the last minute)
TOP_S = float(os.environ.get("GL_TOP_S", "30"))        # top holders per curve (0 = off)
HOLDERS_S = float(os.environ.get("GL_HOLDERS_S", "120"))  # holder count per curve (getProgramAccounts = 10 credits; 0 = off)
WALLET_HOT_S = float(os.environ.get("GL_WALLET_HOT_S", "3"))  # 12-26: full wallet scan when hot (was every tick); known bags are
# read every tick inside the one getMultipleAccounts instead (same 1 s refresh, ~2 fewer calls/s)
GL_RPS = float(os.environ.get("GL_RPS", "3.0"))          # 12-26: own request cap (Helius free plan 10/s shared with grad_arm)
GL_RPS_TRADE = float(os.environ.get("GL_RPS_TRADE", "2.0"))  # ... while grad_arm has a trade open (grad-trade-open.json)
TRADE_FLAG = "grad-trade-open.json"
RPC_MIN_FILE = "gradlive-rpc-min.jsonl"
USD_S = 60.0
KEEP_AFTER_S = 600.0          # a curve that left the watched list stays tracked this long (completion / pool)
MIG_WAIT_S = 900.0            # completed curve: look for its pool this long
SPARK_EVERY_S = 5.0
SPARK_N = 120                 # 10 minutes of real SOL per curve
HIST_S = 330.0                # reserve history kept per curve (5 min windows)
MAX_CURVES = 60
MAX_SANE_SOL = 200.0          # a standard curve completes at ~85 SOL; far above = non-standard quote / decimals
CURVE_FEE_BPS = 125           # estimate (protocol + creator), as grad_arm.CURVE_FEE_BPS
POOL_FEE_BPS_DEFAULT = 125    # estimate when grad-marks.jsonl has no real sells yet
INIT_REAL_TOKEN = 793_100_000_000_000     # standard pump curve: 793.1M tokens (6 decimals) sold on the curve
TOKEN_RENT = 2_039_280        # lamports, SPL token account rent (returned when the account is closed)
WATCH_FILE = "grad-watched.txt"
LOG_FILE = "grad-ride.log"
MARKS_FILE = "grad-marks.jsonl"
COMP_FILE = "grad-completions.jsonl"
SECRET_WORDS = ("KEY", "SECRET", "TOKEN", "URL", "RPC", "PASS", "AUTH")


# -- pure helpers (tested) ------------------------------------------------------------------------------------------
def parse_curve(raw):
    c = gc.parse_curve(raw)
    if c and len(raw) >= 48:
        c["total_supply"] = int.from_bytes(raw[40:48], "little")
    return c


def spl_amount(raw):
    """SPL token account amount (u64 at 64), None if not a token account."""
    return int.from_bytes(raw[64:72], "little") if raw and len(raw) >= 72 else None


def pool_boost(raw):
    """pump_amm Pool virtual_quote_reserves (boost), i128 at 245, as grad_arm.gc_pool_virtual_quote."""
    if not raw or len(raw) < 261:
        return 0
    return max(0, int.from_bytes(raw[245:261], "little", signed=True))


def complete_sol(c):
    return gc.complete_cost(c, CURVE_FEE_BPS)["with_fee"] / 1e9


def price_sol(c):
    """SOL per whole token (6 decimals) at the curve's virtual reserves."""
    return (c["virtual_quote"] / 1e9) / (c["virtual_token"] / 1e6) if c.get("virtual_token") else None


# SOL/USD sources tried in order each USD_S refresh (12-20: Coinbase's v2 spot price
# answered 404 from the box; the exchange ticker and Binance / Kraken back it up).
USD_SOURCES = (
    ("coinbase-exchange", "https://api.exchange.coinbase.com/products/SOL-USD/ticker",
     lambda j: j["price"]),
    ("binance", "https://api.binance.com/api/v3/ticker/price?symbol=SOLUSDT",
     lambda j: j["price"]),
    ("kraken", "https://api.kraken.com/0/public/Ticker?pair=SOLUSD",
     lambda j: list(j["result"].values())[0]["c"][0]),
    ("coinbase-v2", "https://api.coinbase.com/v2/prices/SOL-USD/spot",
     lambda j: j["data"]["amount"]),
)


class Hist:
    """Per-curve reserve history from 1 s reads: trades = real_quote changes between reads (approximate)."""

    def __init__(self):
        self.rows = collections.deque()       # (t, real_quote, price)
        self.trades = collections.deque()     # (t, d_quote lamports)
        self.spark = collections.deque(maxlen=SPARK_N)
        self.last_change = None
        self._spark_t = 0.0

    def add(self, t, c):
        rq, px = c["real_quote"], price_sol(c)
        if self.rows and rq != self.rows[-1][1]:
            self.trades.append((t, rq - self.rows[-1][1]))
            self.last_change = t
        self.rows.append((t, rq, px))
        while self.rows and self.rows[0][0] < t - HIST_S:
            self.rows.popleft()
        while self.trades and self.trades[0][0] < t - HIST_S:
            self.trades.popleft()
        if t - self._spark_t >= SPARK_EVERY_S:
            self.spark.append(round(rq / 1e9, 3))
            self._spark_t = t

    def window(self, t, s):
        tr = [d for (x, d) in self.trades if x >= t - s]
        old = [r for r in self.rows if r[0] <= t - s]
        ref = old[-1] if old else (self.rows[0] if self.rows and self.rows[0][0] <= t - s + 2 else None)
        cur = self.rows[-1] if self.rows else None
        chg = 100 * (cur[2] / ref[2] - 1) if ref and cur and ref[2] else None
        return {"buys": sum(1 for d in tr if d > 0), "sells": sum(1 for d in tr if d < 0),
                "buy_sol": round(sum(d for d in tr if d > 0) / 1e9, 4),
                "sell_sol": round(-sum(d for d in tr if d < 0) / 1e9, 4),
                "chg_pct": round(chg, 2) if chg is not None else None}


def curve_junk(c, cfg):
    """Why the card leaves a watched curve out (None = show it). Same SOL-at-completion skip as grad_arm
    (GRAD_MIN_CURVE_SOL), plus curves that can't be a normal SOL curve (Jerome's first run 12-18: real 0 SOL
    curves with top holder > 100%, and KimchiBull at 727k 'SOL' / $190M mcap)."""
    q = c.get("quote_mint")
    if q and q != gc.WSOL:
        return "quote not SOL"
    at_done = (c["real_quote"] + gc.complete_cost(c, CURVE_FEE_BPS)["lamports"]) / 1e9
    if at_done > MAX_SANE_SOL:
        return "non-standard reserves"
    if at_done < cfg["min_curve_sol"]:
        return "< %.0f SOL at completion" % cfg["min_curve_sol"]
    return None


def mint_supply(raw):
    """SPL mint account supply (u64 at 36), None if not a mint."""
    return int.from_bytes(raw[36:44], "little") if raw and len(raw) >= 82 else None


def curve_view(curve, c, h, t, cfg, sol_usd=None, meta=None, holders=None):
    """One row of the curves table."""
    left = complete_sol(c)
    real = c["real_quote"] / 1e9
    lam = gc.complete_cost(c, CURVE_FEE_BPS)["lamports"] / 1e9
    px = price_sol(c)
    supply = ((meta or {}).get("supply") or c.get("total_supply") or 10 ** 15) / 1e6
    mcap = px * supply if px else None
    at_done = real + lam
    w1, w5 = h.window(t, 60), h.window(t, 300)
    flags = []
    if c.get("is_mayhem"):
        flags.append("mayhem")
    if c.get("is_cashback"):
        flags.append("cashback")
    if c.get("complete"):
        status = "complete"
    elif at_done < cfg["min_curve_sol"]:
        status = "skip: < %.0f SOL at completion" % cfg["min_curve_sol"]
    elif left <= cfg["complete_max_sol"]:
        status = "in fire range"
    elif left <= cfg["prep_sol"]:
        status = "prepped"
    else:
        status = "watching"
    v = {"curve": curve, "mint": (meta or {}).get("mint"), "name": (meta or {}).get("name"),
         "symbol": (meta or {}).get("symbol"), "creator": c.get("creator"), "complete": c.get("complete"),
         "sol_left": round(left, 4), "real_sol": round(real, 3), "sol_at_completion": round(at_done, 2),
         "progress_pct": round(100 * (1 - c["real_token"] / INIT_REAL_TOKEN), 2) if c["real_token"] <= INIT_REAL_TOKEN
         else 0.0, "price_sol": px, "mcap_sol": round(mcap, 2) if mcap else None,
         "mcap_usd": round(mcap * sol_usd) if mcap and sol_usd else None,
         "m1": w1, "m5": w5, "last_trade_s": round(t - h.last_change, 1) if h.last_change else None,
         "spark": list(h.spark), "flags": flags, "status": status}
    if holders:
        v.update({k: holders.get(k) for k in ("holders", "top1_pct", "top10_pct", "dev_pct", "holders_ts", "top_ts")})
    return v


def top_holders(largest, supply_raw, exclude, dev_acct):
    """getTokenLargestAccounts value -> top 1 / top 10 % of supply without `exclude` (the curve's own account)."""
    rows = [(x.get("address"), int(x.get("amount") or 0)) for x in largest or []]
    dev = sum(a for (k, a) in rows if k == dev_acct)
    rows = [a for (k, a) in rows if k not in exclude and a > 0]
    rows.sort(reverse=True)
    s = max(supply_raw or 10 ** 15, sum(rows[:20]) + dev, 1)   # never over 100%
    return {"top1_pct": round(100 * rows[0] / s, 2) if rows else 0.0,
            "top10_pct": round(100 * sum(rows[:10]) / s, 2), "dev_pct": round(100 * dev / s, 2)}


def trade_value(tokens, phase, c=None, base=None, quote=None, boost=0, pool_fee_bps=POOL_FEE_BPS_DEFAULT):
    """Lamports the bag would fetch now. phase curve / frozen / pool."""
    if not tokens:
        return 0
    if phase == "pool" and base and quote is not None:
        return cp.amount_out(tokens, base, quote + boost, pool_fee_bps)
    if phase == "curve" and c:
        return cp.amount_out(tokens, c["virtual_token"], c["virtual_quote"], CURVE_FEE_BPS)
    if phase == "frozen" and c and c.get("virtual_token"):
        return tokens * c["virtual_quote"] // c["virtual_token"]
    return None


def pool_fee_from_marks(path):
    v = []
    try:
        with open(path) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("pool_fee_pct") is not None:
                    v.append(float(r["pool_fee_pct"]))
    except OSError:
        pass
    return (int(round(100 * statistics.median(v))), "median of %d past sells" % len(v)) if v else (
        POOL_FEE_BPS_DEFAULT, "1.25% estimate")


def sniper_cfg(env):
    """The sniper's thresholds from its process env (defaults as grad_arm.from_env_arm)."""
    def f(k, d):
        try:
            return float(env.get(k, d))
        except (TypeError, ValueError):
            return d
    cmax = f("GRAD_COMPLETE_MAX_SOL", 5.0)
    return {"complete_max_sol": cmax, "min_curve_sol": f("GRAD_MIN_CURVE_SOL", 60.0),
            "prep_sol": max(f("GRAD_PREP_SOL", 3.0), cmax + 0.5), "modes": env.get("GRAD_MODES", "complete,race"),
            # 12-19 (Jerome: card labels looked stale): the ride rts filter as the sniper runs it
            "rts_max": f("GRAD_RIDE_MAX_RTS", 0.0), "rts_unknown": env.get("GRAD_RIDE_RTS_UNKNOWN", "skip"),
            "rts_start_sol": max(f("GRAD_RTS_START_SOL", 3.0), cmax + 0.5),
            "rts_max_credits": f("GRAD_RTS_MAX_CREDITS", 3000.0),
            # 12-29 (Jerome: grey out coins that miss the bar): the other ride gates, as the running sniper has them
            "top10_max": f("GRAD_RIDE_MAX_TOP10", 0.0), "top1_max": f("GRAD_RIDE_MAX_TOP1", 0.0),
            "holders_mode": (env.get("GRAD_HOLDERS") or "log").strip().lower()}


# -- 12-29 rts / top 10 / top 1 from grad_arm's own history checkpoints (Jerome: live RTS for the watched coins) ----
# grad_arm (grad_rts.Tracker) saves every watched curve's paged history to GRAD_RTS_DIR/<curve>.json after each page
# and each tail read. Reading those files costs no Helius credit and never touches the sniper. Same maths as
# grad_rts.rts_of / holders_of. The sniper's own gate value can differ a little: it only counts rts once a tail read
# caught up in its current run, and under GRAD_HOLDERS=bal its top 10 / top 1 come from balance reads.
RTS_SUPPLY = 1_000_000_000.0
RTS_FRESH_S = 60.0       # last history / tail read younger than this = fresh


def rts_dir(ps):
    """The sniper's checkpoint dir: GRAD_RTS_DIR from its env (relative to its cwd), else grad-rts beside us."""
    env = (ps or {}).get("env") or {}
    d = env.get("GRAD_RTS_DIR")
    if d and not os.path.isabs(d) and ps and ps.get("pid"):
        try:
            d = os.path.join(os.readlink("/proc/%s/cwd" % ps["pid"]), d)
        except OSError:
            pass
    return d or os.path.join(HERE, "grad-rts")


def rts_from_ckpt(d, t):
    """One grad-rts checkpoint dict -> the card's rts fields (None values while the history is not read)."""
    st = d.get("state") or "new"
    ready = st == "ready"
    w = d.get("w") or {}
    n = len(w)
    both = sum(1 for b in w.values() if b == 3)
    v = sorted((x for x in (d.get("pos") or {}).values() if x > 1.0), reverse=True) if ready else []
    last = max([x for x in (d.get("t_tail"), d.get("t_ready")) if x] or [0]) or None
    return {"rts": round(both / n, 4) if ready and n else None, "rts_state": st, "rts_wallets": n if ready else None,
            "rts_trades": d.get("trades"), "rts_top10": round(sum(v[:10]) / RTS_SUPPLY, 4) if ready else None,
            "rts_top1": round(v[0] / RTS_SUPPLY, 4) if ready and v else (0.0 if ready else None),
            "rts_age_s": round(t - last, 1) if last else None,
            "rts_fresh": bool(ready and last and t - last <= RTS_FRESH_S),
            "rts_tail": bool(d.get("t_tail")), "rts_err": (str(d.get("err") or "")[:80] or None)}


class RtsFiles:
    """Reads <dir>/<curve>.json, re-parsed only when the file's mtime changes."""
    def __init__(self):
        self.cache = {}

    def get(self, rdir, curve, t):
        path = os.path.join(rdir, curve + ".json")
        try:
            mt = os.stat(path).st_mtime
        except OSError:
            self.cache.pop(curve, None)
            return None
        c = self.cache.get(curve)
        if not c or c[0] != mt or c[2] != path:
            try:
                with open(path) as fh:
                    d = json.load(fh)
            except (OSError, ValueError):
                return c[1] if c else None
            c = (mt, d, path)
            self.cache[curve] = c
        return rts_from_ckpt(c[1], t)

    def prune(self, keep):
        for k in [k for k in self.cache if k not in keep]:
            self.cache.pop(k, None)


def bar_check(row, cfg):
    """12-29 (Jerome: grey out the coins currently not passing the bar): which ride gates the coin's numbers fail NOW
    against the running sniper's limits. Unknown numbers (history loading, no file) never fail; they are 'pending'.
    top10 / top1 under GRAD_HOLDERS=bal use the card's balance read (top10_pct, curve account left out), else the
    history value, as the gate does."""
    fails, pending = [], []
    bal = cfg.get("holders_mode") == "bal"

    def chk(name, val, lim, strict):
        if not lim or lim <= 0:
            return
        if val is None:
            pending.append(name)
        elif (val > lim) if strict else (val >= lim):
            fails.append({"gate": name, "val": round(val, 4), "lim": lim})
    rts = row.get("rts")
    chk("rts", rts, cfg.get("rts_max"), True)
    t10 = (row["top10_pct"] / 100 if row.get("top10_pct") is not None else None) if bal else row.get("rts_top10")
    t1 = (row["top1_pct"] / 100 if row.get("top1_pct") is not None else None) if bal else row.get("rts_top1")
    chk("top10", t10, cfg.get("top10_max"), False)
    chk("top1", t1, cfg.get("top1_max"), True)
    return {"fails": fails, "pending": pending, "pass": not fails and not pending}


# -- box I/O --------------------------------------------------------------------------------------------------------
def safe_env(pid):
    out = {}
    try:
        with open("/proc/%s/environ" % pid, "rb") as fh:
            raw = fh.read()
    except OSError:
        return out
    for kv in raw.split(b"\0"):
        k, _, v = kv.decode("utf-8", "replace").partition("=")
        if (k.startswith("GRAD_") or k == "CONFIRM") and not any(w in k for w in SECRET_WORDS):
            out[k] = v[:80]
    return out


def sniper_proc():
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p, "rb") as fh:
                c = fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            continue
        if "grad_arm.py" in c and " run" in c and "gradship" not in c and "gradlive" not in c:
            pid = p.split("/")[2]
            return {"pid": int(pid), "fire": "--fire" in c, "env": safe_env(pid)}
    return None


def shipper_wallet():
    """The --wallet of the running gradship.py (same sniper wallet), so no address has to be typed."""
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p, "rb") as fh:
                c = fh.read().decode("utf-8", "replace").split("\0")
        except OSError:
            continue
        if any("gradship.py" in x for x in c) and "--wallet" in c and c.index("--wallet") + 1 < len(c):
            return c[c.index("--wallet") + 1]
    return None


class Rpc:
    """Kept-alive HTTPS JSON-RPC with per-method call counts. 12-26 (Helius free plan, 10 requests/s shared with the
    sniper): a token bucket at GL_RPS, GL_RPS_TRADE while grad_arm's grad-trade-open.json says a trade is open (fresh
    < 5 s), HTTP status counted per request, a non-JSON body raises with its status."""

    def __init__(self, url, rps=None, rps_trade=None, flag=None, clock=time.monotonic, sleep=time.sleep):
        u = urllib.parse.urlsplit(url)
        self.host, self.path = u.hostname, u.path + ("?" + u.query if u.query else "")
        self.conn = None
        self.calls = collections.Counter()
        self.total = collections.Counter()
        self.status = collections.Counter()
        self.lock = threading.Lock()
        self.rps = GL_RPS if rps is None else rps
        self.rps_trade = GL_RPS_TRADE if rps_trade is None else rps_trade
        self.flag, self.clock, self.sleep = flag, clock, sleep
        self.tokens, self.t = 1.0, clock()
        self._flag_t, self._open = 0.0, False
        self.waited = 0.0

    def trade_open(self):
        if not self.flag:
            return False
        now = time.time()
        if now - self._flag_t >= 0.5:
            self._flag_t = now
            try:
                with open(self.flag) as fh:
                    f = json.load(fh)
                self._open = bool(f.get("open")) and now - float(f.get("t", 0)) < 5.0
            except (OSError, ValueError):
                self._open = False
        return self._open

    def _take(self):
        while True:
            rps = self.rps_trade if self.trade_open() else self.rps
            if rps <= 0:
                return
            now = self.clock()
            self.tokens = min(1.0, self.tokens + (now - self.t) * rps)    # bucket of 1: no bursts
            self.t = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return
            d = (1.0 - self.tokens) / rps
            self.sleep(d)
            self.waited += d

    def __call__(self, method, params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        with self.lock:
            self._take()
            self.calls[method] += 1
            self.total[method] += 1
            for attempt in (0, 1):
                try:
                    if self.conn is None:
                        self.conn = http.client.HTTPSConnection(self.host, timeout=8)
                    self.conn.request("POST", self.path, body, {"Content-Type": "application/json"})
                    r = self.conn.getresponse()
                    raw = r.read()
                except Exception:  # noqa: BLE001 - stale keep-alive: reconnect once
                    self.status["conn_err"] += 1
                    try:
                        self.conn.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self.conn = None
                    if attempt:
                        raise
                    continue
                self.status[r.status] += 1
                try:
                    data = json.loads(raw or b"{}")
                except ValueError:
                    raise RuntimeError("%s: HTTP %s non-JSON: %s" % (method, r.status, raw[:80].decode("utf-8", "replace")))
                if r.status == 429 or (r.status >= 300 and not data.get("error")):
                    raise RuntimeError("%s: HTTP %s %s" % (method, r.status, str(data)[:80]))
                break
        if data.get("error"):
            raise RuntimeError("%s: %s" % (method, str(data["error"])[:160]))
        return data.get("result")


def accounts(rpc, keys):
    """{key: raw bytes | None} in chunks of 100 (base64)."""
    import base64
    out = {}
    keys = list(dict.fromkeys(k for k in keys if k))
    for i in range(0, len(keys), 100):
        part = keys[i:i + 100]
        res = rpc("getMultipleAccounts", [part, {"encoding": "base64", "commitment": "processed"}]) or {}
        for k, v in zip(part, res.get("value") or []):
            out[k] = base64.b64decode(v["data"][0]) if v else None
    return out


class Live:
    def __init__(self, rpc, d, wallet=None, now=time.time):
        self.rpc, self.d, self.wallet, self.now = rpc, d, wallet, now
        self.hist = {}            # curve -> Hist
        self.meta = {}            # curve -> {mint, prog, name, symbol, pool, pool_base, pool_quote, creator_acct, curve_acct}
        self.seen = {}            # curve -> last time in the watched list
        self.state = {}           # curve -> last parsed curve
        self.holders = {}         # curve -> holder stats
        self.rtsf = RtsFiles()    # 12-29 grad_arm's grad-rts checkpoints (free, read-only)
        self.comps = collections.OrderedDict()   # curve -> completion row
        self.open = {}            # mint -> open-trade state
        self.sol_usd, self._usd_t = None, 0.0
        self.sol_usd_src, self.sol_usd_t = None, None
        self._wallet_t, self._wallet_bags, self._hot = 0.0, {}, False
        self._bag_alive = set()
        self.errors = collections.deque(maxlen=5)
        self.pool_fee = pool_fee_from_marks(os.path.join(d, MARKS_FILE))
        self._fee_t = self.now()
        self._load_comps()

    # completions file (checkpoint: a restart keeps them)
    def _load_comps(self):
        try:
            with open(os.path.join(self.d, COMP_FILE)) as fh:
                for line in fh:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and r.get("curve"):
                        self.comps.setdefault(r["curve"], {}).update({k: v for k, v in r.items() if k != "kind"})
        except OSError:
            pass
        while len(self.comps) > 200:
            self.comps.popitem(last=False)

    def _comp_write(self, row):
        with open(os.path.join(self.d, COMP_FILE), "a") as fh:
            fh.write(json.dumps(row) + "\n")
        self.comps.setdefault(row["curve"], {}).update({k: v for k, v in row.items() if k != "kind"})
        self.comps.move_to_end(row["curve"])
        while len(self.comps) > 200:
            self.comps.popitem(last=False)

    def watched(self):
        try:
            with open(os.path.join(self.d, WATCH_FILE)) as fh:
                return [x.strip() for x in fh if x.strip()]
        except OSError:
            return []

    def mint_of(self, curve):
        """The curve's mint: the token account it owns whose bonding-curve PDA is this curve (as grad_arm._prep)."""
        for prog in (gc.TOKEN, gc.TOKEN_2022):
            res = self.rpc("getTokenAccountsByOwner", [curve, {"programId": prog},
                                                       {"encoding": "jsonParsed", "commitment": "confirmed"}]) or {}
            for a in res.get("value") or []:
                info = (((a.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
                m = info.get("mint")
                if m and m != gc.WSOL and cp.pda([b"bonding-curve", cp.key(m)], gc.PUMP) == curve:
                    return m, prog, a.get("pubkey")
        return None, None, None

    def _meta(self, curve, c):
        m = self.meta.get(curve)
        if m is not None:
            return m
        mint, prog, curve_acct = self.mint_of(curve)
        m = {"mint": mint, "prog": prog, "curve_acct": curve_acct}
        if mint:
            acc = gc.derive(mint, curve, None, base_prog=prog)
            m.update(pool=acc["pool"], pool_base=acc["pool_base_token_account"],
                     pool_quote=acc["pool_quote_token_account"])
            if c and c.get("creator"):
                m["creator_acct"] = cp.ata(c["creator"], prog, mint)
            try:
                a = self.rpc("getAsset", {"id": mint}) or {}
                md = (a.get("content") or {}).get("metadata") or {}
                m["name"], m["symbol"] = (md.get("name") or "")[:40] or None, (md.get("symbol") or "")[:16] or None
            except Exception as e:  # noqa: BLE001
                self.errors.append("getAsset %s: %r" % (mint[:8], e))
        self.meta[curve] = m
        return m

    def _holders(self, curve, c, m, t):
        h = self.holders.setdefault(curve, {})
        if not m.get("mint"):
            return h
        to = getattr(self.rpc, "trade_open", None)
        if to is not None and to():
            return h                                     # 12-26: holder reads wait while the sniper has a trade open
        if TOP_S > 0 and t - h.get("top_ts", 0) >= TOP_S:              # 12-26: GL_TOP_S=0 = off
            h["top_ts"] = t                              # set first: a failing read waits TOP_S too
            res = self.rpc("getTokenLargestAccounts", [m["mint"], {"commitment": "confirmed"}]) or {}
            if not m.get("supply"):
                m["supply"] = mint_supply(accounts(self.rpc, [m["mint"]]).get(m["mint"]))
            h.update(top_holders(res.get("value"), m.get("supply") or c.get("total_supply"), {m.get("curve_acct")}, m.get("creator_acct")))
        if HOLDERS_S > 0 and t - h.get("holders_ts", 0) >= HOLDERS_S:  # GL_HOLDERS_S=0 = off
            h["holders_ts"] = t
            filt = [{"memcmp": {"offset": 0, "bytes": m["mint"]}}]
            if m["prog"] == gc.TOKEN:
                filt.append({"dataSize": 165})
            res = self.rpc("getProgramAccounts", [m["prog"], {"encoding": "base64", "commitment": "confirmed",
                                                              "dataSlice": {"offset": 64, "length": 8}, "filters": filt}])
            import base64
            n = 0
            for a in res or []:
                raw = base64.b64decode((a.get("account") or {}).get("data", [""])[0] or "")
                if raw and int.from_bytes(raw[:8], "little") > 0 and a.get("pubkey") != m.get("curve_acct"):
                    n += 1
            h["holders"] = n
        return h

    def _usd(self, t):
        if t - self._usd_t < USD_S:
            return
        self._usd_t = t
        fails = []
        for name, url, pick in USD_SOURCES:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "gradlive/1"})
                with urllib.request.urlopen(req, timeout=5) as r:
                    px = float(pick(json.load(r)))
                if px > 0:
                    self.sol_usd, self.sol_usd_src, self.sol_usd_t = px, name, t
                    # a source answered: drop older SOL/USD errors so the card only shows live faults
                    keep = [e for e in self.errors if not e.startswith("SOL/USD")]
                    self.errors.clear()
                    self.errors.extend(keep)
                    return
            except Exception as e:  # noqa: BLE001
                fails.append("%s %r" % (name, e))
        self.errors.append("SOL/USD: every source failed (%s); price shown is the last good read" % "; ".join(fails))

    def _wallet(self, t):
        """{mint: (raw amount, token account, program)} of pump tokens in the sniper wallet."""
        hot = bool(self.open or self._hot)
        # 12-26: hot with no bag known yet = scan every tick (a new buy shows at once, as before); once a bag is known
        # its token account is read every tick inside getMultipleAccounts and the full scan drops to WALLET_HOT_S
        every = (WALLET_HOT_S if self._wallet_bags else 0.0) if hot else WALLET_IDLE_S
        if not self.wallet or t - self._wallet_t < every:
            return self._wallet_bags
        self._wallet_t = t
        bags = {}
        for prog in (gc.TOKEN, gc.TOKEN_2022):
            res = self.rpc("getTokenAccountsByOwner", [self.wallet, {"programId": prog},
                                                       {"encoding": "jsonParsed", "commitment": "processed"}]) or {}
            for a in res.get("value") or []:
                info = (((a.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
                amt = int(((info.get("tokenAmount") or {}).get("amount")) or 0)
                if amt > 0 and info.get("mint") and info["mint"] != gc.WSOL:
                    bags[info["mint"]] = (amt, a.get("pubkey"), prog)
        self._wallet_bags = bags
        return bags

    def _bags_from_raw(self, bags, raw):
        """12-26: bag amounts from this tick's getMultipleAccounts (token accounts included), so an open trade shows
        live every tick without a wallet scan; an emptied account drops the bag at once, a closed one at the next
        wallet scan."""
        out = {}
        for mint, (amt, acct, prog) in bags.items():
            if raw.get(acct) is not None:
                self._bag_alive.add(acct)
                a = spl_amount(raw[acct])
                if not a:
                    continue
                amt = a
            elif acct in raw and acct in self._bag_alive:
                self._bag_alive.discard(acct)
                continue                                 # read alive before, now gone: closed after the sale
            # None never read alive (node behind a fresh buy): keep the scan's amount
            out[mint] = (amt, acct, prog)
        self._wallet_bags = out
        return out

    def _buy_cost(self, acct):
        """(lamports paid, block time) of the tx that opened this token account (oldest of its last 20 sigs)."""
        sigs = self.rpc("getSignaturesForAddress", [acct, {"limit": 20, "commitment": "confirmed"}]) or []
        sigs = [s for s in sigs if not s.get("err")]
        if not sigs:
            return None, None
        first = sigs[-1]
        tx = self.rpc("getTransaction", [first["signature"], {"encoding": "json", "commitment": "confirmed",
                                                              "maxSupportedTransactionVersion": 1}]) or {}
        meta, msg = tx.get("meta") or {}, (tx.get("transaction") or {}).get("message") or {}
        keys = list(msg.get("accountKeys") or [])
        la = meta.get("loadedAddresses") or {}
        keys += (la.get("writable") or []) + (la.get("readonly") or [])
        if self.wallet not in keys:
            return None, first.get("blockTime")
        i = keys.index(self.wallet)
        paid = meta["preBalances"][i] - meta["postBalances"][i]
        if acct in keys:
            j = keys.index(acct)
            if meta["preBalances"][j] == 0 and meta["postBalances"][j] > 0:
                paid -= meta["postBalances"][j]          # token account rent: comes back when it is closed
        return paid, first.get("blockTime") or tx.get("blockTime")

    def _log_lines(self, mint8):
        try:
            with open(os.path.join(self.d, LOG_FILE), "rb") as fh:
                size = fh.seek(0, os.SEEK_END)
                fh.seek(max(0, size - 96_000))
                lines = fh.read().decode("utf-8", "replace").splitlines()
        except OSError:
            return []
        return [x[:220] for x in lines if mint8 in x and "[garm]" in x][-6:]

    def tick(self):
        t = self.now()
        self._usd(t)
        if t - self._fee_t > 300:
            self.pool_fee, self._fee_t = pool_fee_from_marks(os.path.join(self.d, MARKS_FILE)), t
        ps = sniper_proc()
        cfg = sniper_cfg((ps or {}).get("env") or {})
        rdir = rts_dir(ps)
        self.rtsf.prune(set(self.seen))
        for c in self.watched()[:MAX_CURVES]:
            self.seen[c] = t
        for c in [c for c, s in self.seen.items() if t - s > KEEP_AFTER_S and c not in self.comps_pending()]:
            self.seen.pop(c, None)
            self.hist.pop(c, None)
            self.state.pop(c, None)
            self.holders.pop(c, None)
            self.meta.pop(c, None)
        bags = {}
        try:
            bags = self._wallet(t)
        except Exception as e:  # noqa: BLE001
            self.errors.append("wallet: %r" % (e,))
        bag_curves = {cp.pda([b"bonding-curve", cp.key(m)], gc.PUMP): m for m in bags}
        bag_accts = [v[1] for v in bags.values() if v[1]]
        keys = list(self.seen) + list(self.comps_pending()) + list(bag_curves) + bag_accts
        pools = []
        for c in list(self.comps_pending()) + list(bag_curves):
            m = self.meta.get(c) or {}
            pools += [m.get("pool"), m.get("pool_base"), m.get("pool_quote")]
        raw = accounts(self.rpc, keys + pools)
        bags = self._bags_from_raw(bags, raw)
        bag_curves = {c: m for c, m in bag_curves.items() if m in bags}
        rows, hidden = [], collections.Counter()
        watched = set(self.watched())
        for curve in list(self.seen):
            cst = parse_curve(raw.get(curve))
            if not cst:
                continue
            prev = self.state.get(curve)
            # 12-20 fix (Jerome: completions missing from the card): a bot's MigrateV2 usually lands in the
            # completion slot and moves the curve's SOL to the pool, so the first complete read shows real SOL ~0
            # and the junk check (< GRAD_MIN_CURVE_SOL at completion) dropped it before it was recorded. A curve
            # seen open (and not junk then) that now reads complete is always recorded.
            just_done = bool(cst["complete"] and prev is not None and not prev["complete"]
                             and curve not in self.comps and curve_junk(prev, cfg) is None)
            why = curve_junk(cst, cfg)
            if why and curve not in bag_curves and not just_done:
                if curve in watched:
                    hidden[why] += 1
                self.state[curve] = cst              # no mint / holder / metadata reads for these
                continue
            self.state[curve] = cst
            h = self.hist.setdefault(curve, Hist())
            h.add(t, cst)
            try:
                m = self._meta(curve, cst)
            except Exception as e:  # noqa: BLE001
                self.errors.append("mint %s: %r" % (curve[:8], e))
                continue
            if cst["complete"] and (prev is None or not prev["complete"]) and curve not in self.comps:
                real = cst["real_quote"]
                drained = prev is not None and real < 1e9          # SOL already moved to the pool
                if drained:                                       # SOL at completion from the last open read
                    real = prev["real_quote"] + gc.complete_cost(prev, CURVE_FEE_BPS)["lamports"]
                self._comp_write({"kind": "complete", "curve": curve, "mint": m.get("mint"),
                                  "symbol": m.get("symbol"), "t_complete": round(t, 1),
                                  "real_sol": round(real / 1e9, 3), "seen_before": prev is not None,
                                  "migrated_on_first_read": drained,
                                  # 12-31 (Jerome: skip stats incl. curves that completed outside our window): SOL
                                  # left at our last open read and the sniper's cap then
                                  "left_before_sol": round(complete_sol(prev), 4) if prev is not None else None,
                                  "cap_sol": cfg.get("complete_max_sol")})
            hold = {}
            try:
                hold = self._holders(curve, cst, m, t)
            except Exception as e:  # noqa: BLE001
                self.errors.append("holders %s: %r" % (curve[:8], e))
            if not cst["complete"] and curve in watched:
                v = curve_view(curve, cst, h, t, cfg, self.sol_usd, m, hold)
                try:
                    v.update(self.rtsf.get(rdir, curve, t) or {"rts": None, "rts_state": None})
                except Exception as e:  # noqa: BLE001
                    self.errors.append("rts %s: %r" % (curve[:8], e))
                v["bar"] = bar_check(v, cfg)
                rows.append(v)
        # completed curves: the pool appearing = migrated
        for curve in list(self.comps_pending()):
            row = self.comps[curve]
            m = self.meta.get(curve) or {}
            if m.get("pool") and raw.get(m["pool"]) is not None:
                self._comp_write({"kind": "migrated", "curve": curve, "t_pool": round(t, 1),
                                  "lag_s": round(t - row["t_complete"], 1)})
            elif t - row.get("t_complete", t) > MIG_WAIT_S:
                self._comp_write({"kind": "no_pool", "curve": curve, "t_gave_up": round(t, 1)})
        rows.sort(key=lambda r: r["sol_left"])
        self._hot = any(r["status"] == "in fire range" for r in rows) or any(
            t - r.get("t_complete", 0) < 60 for r in self.comps.values())
        opens = self._opens(t, bags, bag_curves, raw)
        comps = []
        for curve, r in list(self.comps.items())[-30:][::-1]:
            comps.append(dict(r, curve=curve))
        calls = dict(self.rpc.calls)
        return {"v": 1, "box_ts": t, "tick_s": TICK_S, "sol_usd": self.sol_usd, "sol_usd_src": self.sol_usd_src,
                "sol_usd_age_s": round(t - self.sol_usd_t, 1) if self.sol_usd_t is not None else None, "cfg": cfg,
                "sniper": {"pid": ps["pid"], "fire": ps["fire"]} if ps else None, "wallet": self.wallet,
                "curves": rows, "hidden": dict(hidden), "open": opens, "completions": comps, "pool_fee": self.pool_fee[1],
                "calls_total": dict(self.rpc.total), "calls": calls, "errors": list(self.errors)}

    def comps_pending(self):
        return [c for c, r in self.comps.items() if not r.get("t_pool") and not r.get("t_gave_up")
                and self.now() - r.get("t_complete", 0) <= MIG_WAIT_S]

    def _opens(self, t, bags, bag_curves, raw):
        out = []
        for curve, mint in bag_curves.items():
            amt, acct, prog = bags[mint]
            cst = parse_curve(raw.get(curve))
            if not cst:
                continue                                 # not a pump curve token (spam / other): not ours
            o = self.open.get(mint)
            if o is None:
                o = self.open[mint] = {"mint": mint, "curve": curve, "acct": acct, "first_t": t,
                                       "spark": collections.deque(maxlen=300), "trades": collections.deque(maxlen=20)}
            if o.get("cost") is None and t - o.get("cost_t", 0) >= 3 and t - o["first_t"] < 300:
                o["cost_t"] = t                          # the buy tx may not be confirmed yet: retry every 3 s
                try:
                    o["cost"], o["buy_bt"] = self._buy_cost(acct)
                except Exception as e:  # noqa: BLE001
                    self.errors.append("buy cost %s: %r" % (mint[:8], e))
            m = self.meta.get(curve)
            if m is None:
                try:
                    m = self._meta(curve, cst)
                except Exception as e:  # noqa: BLE001
                    self.errors.append("mint %s: %r" % (mint[:8], e))
                    m = {}
            pool_raw = raw.get(m.get("pool")) if m.get("pool") else None
            base, quote = spl_amount(raw.get(m.get("pool_base"))), spl_amount(raw.get(m.get("pool_quote")))
            if pool_raw is not None and base:
                phase = "pool"
                o.setdefault("pool_t", t)
                if o.get("last_q") is not None and quote != o["last_q"]:
                    o["trades"].append({"t": round(t, 1), "side": "buy" if quote > o["last_q"] else "sell",
                                        "sol": round(abs(quote - o["last_q"]) / 1e9, 4)})
                o["last_q"] = quote
            elif cst["complete"]:
                phase = "frozen"
            else:
                phase = "curve"
            boost = pool_boost(pool_raw)
            val = trade_value(amt, phase, cst, base, quote, boost, self.pool_fee[0])
            cost = o.get("cost")
            pnl = (val - cost) / 1e9 if val is not None and cost else None
            pct = round(100 * (val - cost) / cost, 2) if val is not None and cost else None
            if pct is not None:
                o["spark"].append(pct)
            out.append({"mint": mint, "curve": curve, "symbol": m.get("symbol"), "name": m.get("name"),
                        "tokens": amt, "phase": phase, "cost_sol": round(cost / 1e9, 6) if cost else None,
                        "value_sol": round(val / 1e9, 6) if val is not None else None,
                        "pnl_sol": round(pnl, 6) if pnl is not None else None, "pnl_pct": pct,
                        "since_buy_s": round(t - o["buy_bt"], 0) if o.get("buy_bt") else None,
                        "since_pool_s": round(t - o["pool_t"], 1) if o.get("pool_t") else None,
                        "pool": m.get("pool"), "pool_base": base, "pool_quote_sol": round(quote / 1e9, 3)
                        if quote is not None else None, "boost_sol": round(boost / 1e9, 3),
                        "pool_fee_bps": self.pool_fee[0], "pool_fee_src": self.pool_fee[1],
                        "trades": list(o["trades"])[::-1], "spark": list(o["spark"]),
                        "log": self._log_lines(mint[:8])})
        for mint in [x for x in self.open if x not in bags]:
            self.open.pop(mint, None)                    # sold (balance 0) or account closed
        return out


def post(url, tok, snap):
    req = urllib.request.Request(url, data=json.dumps(snap).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Box-Token": tok,
                                          "User-Agent": "gradlive/1"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.load(r)


def token():
    t = os.environ.get("DIPSHIP_TOKEN", "").strip()
    if not t:
        try:
            with open(os.path.expanduser("~/.dipship_token")) as fh:
                t = fh.read().strip()
        except OSError:
            t = ""
    return t


def main(argv=None):  # pragma: no cover - box I/O
    a = list(sys.argv[1:] if argv is None else argv)
    if not a or a[0] not in ("run", "once"):
        print(__doc__)
        return 1
    opt = lambda k, d=None: a[a.index(k) + 1] if k in a else d  # noqa: E731
    d = opt("--dir", HERE)
    wallet = opt("--wallet", os.environ.get("GRADSHIP_WALLET")) or shipper_wallet()
    url = opt("--url", os.environ.get("GRADLIVE_URL", "https://supermeme.fly.dev/api/boxgrad/live"))
    envk = "HELIUS_API_KEY" if os.environ.get("HELIUS_API_KEY") else "HELIUS_MAIN_KEY"
    k = os.environ.get(envk)
    if not k:
        print("FAIL: no HELIUS_API_KEY / HELIUS_MAIN_KEY in the env (run after: set -a; . ~/.shredenv; set +a)")
        return 1
    rpc = Rpc("https://mainnet.helius-rpc.com/?api-key=" + k, flag=os.path.join(d, TRADE_FLAG))
    live = Live(rpc, d, wallet=wallet)
    if a[0] == "once":
        live.tick()
        time.sleep(1.2)
        s = live.tick()
        print("rpc key from %s | sniper %s | curves %d | hidden %s | open %d | completions %d | SOL/USD %s | pool fee %s" % (
            envk, s["sniper"], len(s["curves"]), s["hidden"] or 0, len(s["open"]), len(s["completions"]),
            s["sol_usd"], s["pool_fee"]))
        print("  (1m / 5m txns, change and 'last' need reads over time: they stay 0 / None here and fill in run mode)")
        for r in s["curves"][:15]:
            print("  %-10s %-8s left %7.3f SOL real %6.2f prog %5.1f%% mcap $%s 1m b%d/s%d 5m b%d/s%d last %ss "
                  "top1 %s%% top10 %s%% dev %s%% holders %s | %s" % (
                      (r["symbol"] or "?")[:10], (r["mint"] or "?")[:8], r["sol_left"], r["real_sol"],
                      r["progress_pct"], r["mcap_usd"], r["m1"]["buys"], r["m1"]["sells"], r["m5"]["buys"],
                      r["m5"]["sells"], r["last_trade_s"], r.get("top1_pct"), r.get("top10_pct"), r.get("dev_pct"),
                      r.get("holders"), r["status"]))
        for o in s["open"]:
            print("  OPEN %s %s phase %s cost %s value %s pnl %s (%s%%)" % (
                o["symbol"], o["mint"][:8], o["phase"], o["cost_sol"], o["value_sol"], o["pnl_sol"], o["pnl_pct"]))
        print("calls: %s | errors: %s" % (s["calls_total"], s["errors"] or "none"))
        return 0
    tok = token()
    if not tok:
        print("FAIL: no token (set DIPSHIP_TOKEN or write it to ~/.dipship_token)")
        return 1
    lock = open("/tmp/gradlive.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("gradlive already running")
        return 1
    try:
        os.nice(10)
    except OSError:
        pass
    print("gradlive: %s -> %s every %.1f s (rpc key from %s, wallet %s) | request cap %.1f/s, %.1f/s while a trade "
          "is open | top holders every %.0f s, holder count every %.0f s (paused while a trade is open) | wallet %.0f s "
          "idle / %.0f s hot" % (d, url, TICK_S, envk, wallet, rpc.rps, rpc.rps_trade, TOP_S, HOLDERS_S,
                                  WALLET_IDLE_S, WALLET_HOT_S), flush=True)
    latest, ev = [None], threading.Event()

    def sender():
        last_err = 0.0
        while True:
            ev.wait()
            ev.clear()
            try:
                post(url, tok, latest[0])
            except Exception as e:  # noqa: BLE001
                if time.time() - last_err > 60:
                    print("%s post error: %r" % (time.strftime("%H:%M:%S", time.gmtime()), e), flush=True)
                    last_err = time.time()
    threading.Thread(target=sender, daemon=True).start()
    minute = time.time()
    while True:
        t0 = time.time()
        try:
            latest[0] = live.tick()
            ev.set()
        except Exception as e:  # noqa: BLE001
            print("%s tick error: %r" % (time.strftime("%H:%M:%S", time.gmtime()), e), flush=True)
        if time.time() - minute >= 60:
            s = latest[0] or {}
            secs = time.time() - minute
            n = sum(rpc.calls.values())
            print("%s curves %d open %d | %d requests (%.2f/s, cap %.1f / %.1f with a trade open) | HTTP %s | calls "
                  "last min %s | errors %s" % (
                      time.strftime("%H:%M:%S", time.gmtime()), len(s.get("curves") or []), len(s.get("open") or []),
                      n, n / secs, rpc.rps, rpc.rps_trade, dict(rpc.status) or "-", dict(rpc.calls),
                      list(live.errors)[-2:] or "none"), flush=True)
            try:
                with open(os.path.join(d, RPC_MIN_FILE), "a") as fh:
                    fh.write(json.dumps({"kind": "gl_rpc_min", "proc": "gradlive", "t": round(time.time(), 1),
                                         "secs": round(secs, 1), "requests": n, "rps": round(n / secs, 2),
                                         "http": {str(k): v for k, v in rpc.status.items()},
                                         "calls": dict(rpc.calls), "trade_open": rpc.trade_open()}) + "\n")
            except OSError:
                pass
            rpc.calls.clear()
            rpc.status.clear()
            minute = time.time()
        time.sleep(max(0.05, TICK_S - (time.time() - t0)))


if __name__ == "__main__":
    sys.exit(main())
