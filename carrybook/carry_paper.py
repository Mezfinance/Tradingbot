"""MZFq funding-carry PAPER book (no orders, no keys). Its own book, separate from the shortbook.
CURRENT RULE (12-06): the backtest's settled 24 h trailing-sum entry and exit, see the last paragraph. History:
Negative-funding carry on Bybit, on the LIVE funding rate (12-04, Jerome: pounce as soon as it exists): when a USDT
perp's current-period funding rate (tickers `fundingRate`, normalised to %/day on that perp's own interval) pays the
long >= ENTRY %/day, the coin is borrowable on Bybit spot margin and the live borrow %/day is below it, paper-open long
perp (at the ask) + borrow-and-sell spot (at the bid), equal USD. Each poll books every new funding settlement (long
receives -rate x perp notional) and accrues borrow at Bybit's public hourly rate for the VIP level. Exits at once on a
positive settlement after entry or a positive live rate, when live borrow %/day >= live funding %/day, when the live
rate cools under ENTRY x EXIT_FRAC, or after CAP_DAYS (perp at the bid, spot bought back at the ask).
VIP tier (12-04, Jerome): the book assumes the Bybit VIP tier its own numbers would earn, recomputed every poll:
the highest of the asset-balance tier (NAV = CAPITAL + realized: 100k/250k/500k/1M/2M -> VIP 1-5) and the 30-day
volume tiers (spot 1M/5M/10M/25M/50M, derivatives 10M/25M/50M/100M/250M; each open and close adds the size to both).
That tier picks the borrow caps and hourly rates from /v5/spot-margin-trade/data and the taker fees (TIER_FEES, spot +
perp taker per side; third-party table, check against Bybit's fee page). CARRY_VIP pins a level name instead, and
CARRY_FEE >= 0 pins a flat round-trip fee %.
Size = min(MAX_USD, TURN_FRAC x spot 24 h turnover, OI_FRAC x perp OI, max borrow x spot bid, free capital / CAP_MULT,
depth), depth (12-04, Jerome) = the largest size whose round trip walked on the live order books (perp asks + spot
bids to open, perp bids + spot asks to close) costs <= SLIP_MAX % beyond the touch. Both legs fill at the order-book
VWAP for their size at open and for the held quantities at close (touch fills only if the books can't be read).
Single file, stdlib only, so it runs on shortbook-paper beside the shortbook without a deploy:
  python carry_paper.py run      # loop forever (POLL_S)
  python carry_paper.py once     # one cycle, prints what it did
  python carry_paper.py report   # open + closed positions, NAV
Env (all optional): CARRY_DB=/data/carry/paper.db CARRY_CAPITAL=100000 CARRY_MAX_USD=20000 CARRY_TURN_FRAC=0.02
CARRY_OI_FRAC=0.05 CARRY_CAP_MULT=2 CARRY_ENTRY=2 CARRY_EXIT_FRAC=0.5 CARRY_FEE=-1 (tier fees) CARRY_SLIP_MAX=0.5 CARRY_CAP_DAYS=30
CARRY_POLL_S=60 CARRY_BORROW_FALLBACK=0.44 (%/day) CARRY_VIP=auto CARRY_MIN_USD=500 CARRY_COOLDOWN_H=6
After any close the perp is blocked until its live rate has cooled under the exit level AND COOLDOWN_H has passed.
12-05 (Jerome, after the book churned on live flips): exits use SETTLED funding only, as in the backtest: the mean of
the last 24 h of settlements (since entry while younger than 24 h), per day; exit when it is under ENTRY x EXIT_FRAC
or borrow %/day is at or above it, never before the first settlement after entry; no exit on a live-rate flip or one
positive print. Entry also needs the next COST_SETTLES expected settlements at the live rate to pay COST_MULT x the
round trip (fees + touch spreads + order-book walk). CARRY_COST_SETTLES=2 CARRY_COST_MULT=2.
12-06 (Jerome: "no need to pounce early, use the rule that worked in backtesting"): entry AND exit are now exactly
research/carry/basis_check.py's rule, on settled funding only. trail = sum of the settled rates in the 24 h up to and
including the latest settlement, in % (the long earns -trail). Open when the long's trail >= ENTRY (2) on a perp with
>= 24 h of funding history that is Bybit-borrowable with a spot market; exit at a settlement after entry when the
long's trail < ENTRY x EXIT_FRAC (1), or at CAP_DAYS. After a close the perp re-arms once its trail is back under the
exit level. No live-rate, borrow-vs-funding, positive-print or cost-test rules (COST_MULT and COOLDOWN_H default 0 =
off; borrow is still accrued as a cost). Depth cap + VWAP fills stay (execution realism, not a rule)."""
from __future__ import annotations
import json, os, sqlite3, sys, time, urllib.request
from urllib.parse import urlencode

E = os.environ
def _e(k, d): return type(d)(E.get("CARRY_" + k, d))
CFG = dict(DB=_e("DB", "/data/carry/paper.db"), CAPITAL=_e("CAPITAL", 100000.0), MAX_USD=_e("MAX_USD", 20000.0),
           TURN_FRAC=_e("TURN_FRAC", 0.02), OI_FRAC=_e("OI_FRAC", 0.05), CAP_MULT=_e("CAP_MULT", 2.0),
           ENTRY=_e("ENTRY", 2.0), EXIT_FRAC=_e("EXIT_FRAC", 0.5), FEE=_e("FEE", -1.0), CAP_DAYS=_e("CAP_DAYS", 30.0),
           POLL_S=_e("POLL_S", 60.0), BORROW_FALLBACK=_e("BORROW_FALLBACK", 0.44), VIP=_e("VIP", "auto"),
           MIN_USD=_e("MIN_USD", 500.0), COOLDOWN_H=_e("COOLDOWN_H", 0.0), SLIP_MAX=_e("SLIP_MAX", 0.5),
           COST_SETTLES=_e("COST_SETTLES", 2.0), COST_MULT=_e("COST_MULT", 0.0), BORROW_GATE=_e("BORROW_GATE", 0))
API = "https://api.bybit.com"
ASSET_TIERS = [100e3, 250e3, 500e3, 1e6, 2e6]          # USD balance for VIP 1..5 (Bybit VIP page, 2026-10)
SPOT_TIERS = [1e6, 5e6, 10e6, 25e6, 50e6]              # 30-day spot volume for VIP 1..5
DERIV_TIERS = [10e6, 25e6, 50e6, 100e6, 250e6]         # 30-day derivatives volume for VIP 1..5
TIER_FEES = {0: 0.155, 1: 0.12, 2: 0.115, 3: 0.11, 4: 0.092, 5: 0.082}   # % per side, spot taker + perp taker

def level_num(name):
    """Bybit vipLevel name -> 0..5 ("No VIP" = 0, "VIP-1"/"VIP 1" = 1 ...); None for Pro/Supreme/unknown."""
    n = "".join(ch for ch in str(name).lower() if ch.isalnum())
    if n in ("novip", "vip0"): return 0
    if n.startswith("vip") and n[3:].isdigit() and int(n[3:]) <= 5: return int(n[3:])
    return None

def tier_from(nav, spot_vol, perp_vol):
    t = lambda x, th: sum(x >= v for v in th)
    return max(t(nav, ASSET_TIERS), t(spot_vol, SPOT_TIERS), t(perp_vol, DERIV_TIERS))
SCHEMA = """
CREATE TABLE IF NOT EXISTS positions (id INTEGER PRIMARY KEY, base TEXT, perp TEXT, spot TEXT, opened REAL, size_usd REAL,
  perp_qty REAL, perp_px REAL, spot_qty REAL, spot_px REAL, entry_trailing REAL, fee_usd REAL DEFAULT 0,
  funding_usd REAL DEFAULT 0, borrow_usd REAL DEFAULT 0, last_fund_ts REAL, last_borrow_ts REAL, last_perp REAL,
  last_spot REAL, closed REAL, exit_perp_px REAL, exit_spot_px REAL, pnl_usd REAL, reason TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS funding (pos_id INTEGER, ts REAL, rate REAL, usd REAL, PRIMARY KEY (pos_id, ts));
CREATE TABLE IF NOT EXISTS equity (ts REAL PRIMARY KEY, nav REAL, realized REAL, unrealized REAL, open_n INTEGER, used REAL);
CREATE TABLE IF NOT EXISTS events (ts REAL, kind TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS blocked (perp TEXT PRIMARY KEY, since REAL);
"""

def norm(b: str) -> str:
    for p in ("1000000", "100000", "10000", "1000", "1M"):
        if b.startswith(p) and len(b) > len(p) + 1: return b[len(p):]
    return b
def f(x, d=None):
    try: return float(x)
    except (TypeError, ValueError): return d

class Bybit:
    """Public GETs only."""
    def __init__(self, pace=0.15):
        self.pace, self.last = pace, 0.0
    def get(self, path, params):
        for k in range(4):
            w = self.last + self.pace - time.time()
            if w > 0: time.sleep(w)
            self.last = time.time()
            try:
                req = urllib.request.Request(f"{API}{path}?{urlencode(params)}", headers={"User-Agent": "carry-paper"})
                d = json.load(urllib.request.urlopen(req, timeout=20))
                if d.get("retCode") == 0: return d.get("result") or {}
            except Exception:
                pass
            time.sleep(2 * 2 ** k)
        return None
    def perps(self):
        out, cur = {}, None
        while True:
            r = self.get("/v5/market/instruments-info", {"category": "linear", "limit": 1000, **({"cursor": cur} if cur else {})})
            if r is None: return out or None
            for s in r.get("list") or []:
                if s.get("contractType") == "LinearPerpetual" and s.get("quoteCoin") == "USDT" and s.get("status") == "Trading":
                    out[s["symbol"]] = norm(s["baseCoin"])
            cur = r.get("nextPageCursor")
            if not cur: return out
    def orderbook(self, cat, sym):
        """(asks, bids) as [(price, qty)] best first, or None."""
        r = self.get("/v5/market/orderbook", {"category": cat, "symbol": sym, "limit": 200 if cat == "spot" else 500})
        if not r: return None
        return [(float(a), float(b)) for a, b in r.get("a") or []], [(float(a), float(b)) for a, b in r.get("b") or []]
    def tickers(self, cat):
        r = self.get("/v5/market/tickers", {"category": cat})
        return {t["symbol"]: t for t in (r or {}).get("list") or []} if r is not None else None
    def borrow_levels(self):
        """{vipLevel name: {coin: (hourly rate, max borrow qty per account)}} for borrowable coins, every level."""
        r = self.get("/v5/spot-margin-trade/data", {})
        if r is None: return None
        out = {}
        for lvl in r.get("vipCoinList") or []:
            m = out.setdefault(lvl.get("vipLevel"), {})
            for c in lvl.get("list") or []:
                if c.get("borrowable"):
                    m[c["currency"]] = (f(c.get("hourlyBorrowRate"), 0.0), f(c.get("maxBorrowingAmount"), 0.0))
        return out
    def borrow(self, vip):
        lv = self.borrow_levels()
        return None if lv is None else lv.get(vip, {})
    def funding(self, sym, since):
        r = self.get("/v5/market/funding/history", {"category": "linear", "symbol": sym, "startTime": int(since * 1000),
                                                     "endTime": int(time.time() * 1000), "limit": 200})
        if r is None: return None
        return sorted((int(x["fundingRateTimestamp"]) / 1000, float(x["fundingRate"])) for x in r.get("list") or [])

def fund_day(rows, now, pt):
    """%/day the long earns at the latest settled rate (None if nothing settled)."""
    settled = [r for t, r in rows if t <= now]
    if not settled: return None
    ih = f(pt.get("fundingIntervalHour"), 8.0) or 8.0
    return -settled[-1] * 100 * 24 / ih

def live_day(pt):
    """%/day the long earns at the live (current-period, predicted) funding rate, on the perp's own interval."""
    r = f(pt.get("fundingRate"))
    if r is None: return None
    ih = f(pt.get("fundingIntervalHour"), 8.0) or 8.0
    return -r * 100 * 24 / ih

def walk_usd(levels, usd):
    """(qty, vwap) to trade `usd` through `levels` (best first); None if the book is too thin."""
    got = cost = 0.0
    for px, q in levels:
        take = min(q, (usd - cost) / px)
        got += take; cost += take * px
        if cost >= usd * (1 - 1e-9): return got, cost / got
    return None

def walk_qty(levels, qty):
    """vwap to trade `qty` coins through `levels`; None if the book is too thin."""
    got = cost = 0.0
    for px, q in levels:
        take = min(q, qty - got)
        got += take; cost += take * px
        if got >= qty * (1 - 1e-9): return cost / got
    return None

def round_trip_slip(books, usd):
    """% of size lost beyond the touch on open (buy perp asks, sell spot bids) + close (sell perp bids, buy spot asks)
    if all four sides were walked on today's books; None if any side can't take it."""
    (pa, pb), (sa, sb) = books
    legs = [(pa, +1), (sb, -1), (pb, -1), (sa, +1)]
    tot = 0.0
    for lv, sign in legs:
        if not lv: return None
        w = walk_usd(lv, usd)
        if w is None: return None
        tot += sign * (w[1] / lv[0][0] - 1) * 100
    return tot

def depth_cap(books, hi, slip_max):
    """Largest size <= hi (USD) whose round_trip_slip is <= slip_max %."""
    ok = lambda x: (lambda v: v is not None and v <= slip_max)(round_trip_slip(books, x))
    if ok(hi): return hi
    lo = 0.0
    for _ in range(30):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if ok(mid) else (lo, mid)
    return lo

def trail_at(rows, now):
    """(T, %) for the latest settlement T <= now: what the long earned over the 24 h up to T (backtest trailing sum,
    sign flipped). (None, None) if nothing settled."""
    ts = [t for t, _ in rows if t <= now]
    if not ts: return None, None
    T = max(ts)
    return T, -sum(r for t, r in rows if T - 86400 < t <= T) * 100

def trailing(rows, now):
    """Sum of settled funding rates in the last 24 h, in % (negative = longs receive)."""
    return sum(r for t, r in rows if now - 86400 < t <= now) * 100

class Book:
    def __init__(self, cfg=CFG, api=None, now=time.time, log=print):
        os.makedirs(os.path.dirname(cfg["DB"]) or ".", exist_ok=True)
        self.c, self.api, self.now, self.log = cfg, api or Bybit(), now, log
        self.db = sqlite3.connect(cfg["DB"], isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.perp_map, self.borrow_map, self.ref_ts = {}, {}, 0.0
        self.levels, self.tier, self.level_name = {}, None, None
        self.fcache = {}                             # perp -> [refetch_at, rows] (settled funding, last ~30 h)

    def settled(self, s, pt, now):
        """Settled funding rows for a perp, refetched only once its next settlement has passed (cheap per poll)."""
        c = self.fcache.get(s)
        if c is not None and now < c[0]: return c[1]
        rows = self.api.funding(s, now - 30 * 3600)
        if rows is None:
            if c is not None: c[0] = now + 120
            return c[1] if c else None
        nxt = (f(pt.get("nextFundingTime"), 0) or 0) / 1000
        due = c[2] if c and len(c) > 2 else 0          # settlement we were waiting for
        if due and (not rows or rows[-1][0] < due - 1):
            at = now + 60                              # Bybit hasn't published it yet: retry soon
        else:
            at = nxt + 30 if nxt > now else now + 900
        self.fcache[s] = [at, rows, nxt]
        return rows

    def trail_ok(self, s, pt, now):
        """The long's backtest trailing % at the latest settlement, or None (no data / < 24 h of history)."""
        rows = self.settled(s, pt, now)
        if not rows: return None
        T, tr = trail_at(rows, now)
        if T is None or rows[0][0] > T - 86400 + 1: return None
        return tr

    def ev(self, kind, **d):
        self.db.execute("INSERT INTO events VALUES (?,?,?)", (self.now(), kind, json.dumps(d)))
        self.log(time.strftime("%m-%d %H:%M:%S", time.gmtime(self.now())), kind, json.dumps(d))

    def open_pos(self):
        return self.db.execute("SELECT * FROM positions WHERE status='open'").fetchall()

    def volume30(self, now):
        """30-day (spot, perp) volume in USD: each open and each close trades the size on both legs."""
        q = "SELECT COALESCE(SUM(size_usd),0) FROM positions WHERE {} >= ?"
        v = sum(self.db.execute(q.format(c), (now - 30 * 86400,)).fetchone()[0] for c in ("opened", "closed"))
        return v, v

    def set_tier(self, now):
        """Pick the VIP tier the book's own balance / volume would earn and the borrow table for it."""
        sv, pv = self.volume30(now)
        if self.c["VIP"] != "auto":
            want, name = level_num(self.c["VIP"]) or 0, self.c["VIP"]
        else:
            want = tier_from(max(self.c["CAPITAL"], self.c["CAPITAL"] + self.realized()), sv, pv)   # 12-11: never below the capital tier
            have = sorted((n, k) for k in self.levels for n in [level_num(k)] if n is not None and n <= want)
            name = have[-1][1] if have else None
        if name in self.levels and self.levels[name] is not self.borrow_map:
            self.borrow_map = self.levels[name]
        if (want, name) != (self.tier, self.level_name):
            if self.tier is not None or want:
                self.ev("tier", tier=want, level=name, nav=round(self.c["CAPITAL"] + self.realized()),
                        spot_vol30=round(sv), perp_vol30=round(pv))
            self.tier, self.level_name = want, name

    def fee_side(self, size):
        """Fee for one end (open or close) of a position: flat FEE/2 % if pinned, else the tier's taker fees."""
        pct = self.c["FEE"] / 2 if self.c["FEE"] >= 0 else TIER_FEES.get(self.tier or 0, TIER_FEES[0])
        return size * pct / 100

    def realized(self):
        return self.db.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM positions WHERE status='closed'").fetchone()[0]

    def cycle(self):
        now = self.now()
        if now - self.ref_ts > 3600 or not self.perp_map:
            pm = self.api.perps()
            if pm: self.perp_map = pm
            lv = self.api.borrow_levels() if hasattr(self.api, "borrow_levels") else {"No VIP": self.api.borrow("No VIP")}
            if lv is not None and all(v is not None for v in lv.values()): self.levels = lv
            self.ref_ts = now
        self.set_tier(now)
        lin, spot = self.api.tickers("linear"), self.api.tickers("spot")
        if not lin or not spot:
            self.ev("skip", why="tickers unavailable"); return
        held = {p["perp"]: p for p in self.open_pos()}
        blocked = {r[0]: r[1] for r in self.db.execute("SELECT perp, since FROM blocked")}
        exit_lvl = self.c["ENTRY"] * self.c["EXIT_FRAC"]
        for s, since in blocked.items():          # re-arm once the settled trail is back under the exit level
            if s in held or s not in lin: continue
            tr = self.trail_ok(s, lin[s], now)
            if tr is not None and tr < exit_lvl and now - since >= self.c["COOLDOWN_H"] * 3600:
                self.db.execute("DELETE FROM blocked WHERE perp=?", (s,))
        blocked = {r[0] for r in self.db.execute("SELECT perp FROM blocked")}
        for s, p in held.items():
            rows = self.api.funding(s, min(now - 26 * 3600, p["last_fund_ts"] or now))
            if rows is None: continue
            st = spot.get(p["spot"]) or {}
            self.mark(p, rows, lin.get(s) or {}, st, now)
        for s, pt in lin.items():
            if s in held or s in blocked or s not in self.perp_map: continue
            tr = self.trail_ok(s, pt, now)
            if tr is not None and tr >= self.c["ENTRY"]:
                base, ld = self.perp_map[s], tr
                self.try_open(s, base, ld, pt, spot.get(f"{base}USDT") or {}, now)
        self.equity(lin, spot, now)

    def try_open(self, s, base, ld, pt, st, now):
        """ld = the long's backtest trailing funding % (settled, 24 h up to the latest settlement)."""
        if base not in self.borrow_map or not st:
            self.ev("pass", perp=s, trail=round(ld, 3), why="no spot" if not st else "not borrowable"); return
        ask, sbid = f(pt.get("ask1Price")) or f(pt.get("lastPrice")), f(st.get("bid1Price")) or f(st.get("lastPrice"))
        if not ask or not sbid:
            return
        rate_h, max_qty = self.borrow_map[base]
        if self.c.get("BORROW_GATE") and rate_h * 2400 >= ld:
            self.ev("pass", perp=s, trail=round(ld, 3), why=f"borrow {rate_h*2400:.2f}%/d >= trail funding {ld:.2f}%"); return
        used = sum(p["size_usd"] for p in self.open_pos()) * self.c["CAP_MULT"]
        nav = self.c["CAPITAL"] + self.realized()
        lims = {"max": self.c["MAX_USD"], "turnover": self.c["TURN_FRAC"] * (f(st.get("turnover24h"), 0) or 0),
                "oi": self.c["OI_FRAC"] * (f(pt.get("openInterestValue"), 0) or 0), "borrow": max_qty * sbid if max_qty else 0,
                "capital": max(0.0, nav - used) / self.c["CAP_MULT"]}
        size, why = min((v, k) for k, v in lims.items())
        books = self.books(s, f"{base}USDT")
        if books:                                    # 12-04 Jerome: size to live depth, fill at the book VWAP
            cap = depth_cap(books, size, self.c["SLIP_MAX"])
            if cap < size: size, why = cap, "depth"
        if size < self.c["MIN_USD"]:
            self.ev("pass", perp=s, trail=round(ld, 3), why=f"size ${size:,.0f} limited by {why}", tier=self.tier); return
        # 12-05 Jerome: the next COST_SETTLES expected settlements must pay COST_MULT x the full round trip
        ih = f(pt.get("fundingIntervalHour"), 8.0) or 8.0
        pbid, sask = f(pt.get("bid1Price")) or ask, f(st.get("ask1Price")) or sbid
        cost = (2 * self.fee_side(size) / size * 100 + (ask / pbid - 1) * 100 + (sask / sbid - 1) * 100
                + ((round_trip_slip(books, size) or 0.0) if books else 0.0))
        exp = ld * ih * self.c["COST_SETTLES"] / 24
        if self.c["COST_MULT"] > 0 and exp < self.c["COST_MULT"] * cost:
            self.ev("pass", perp=s, trail=round(ld, 3), why=f"expected {exp:.2f}% < {self.c['COST_MULT']:g} x cost {cost:.2f}%",
                    size=round(size)); return
        if books:
            ask = walk_usd(books[0][0], size)[1]
            sbid = walk_usd(books[1][1], size)[1]
        fee = self.fee_side(size)
        self.db.execute("""INSERT INTO positions (base, perp, spot, opened, size_usd, perp_qty, perp_px, spot_qty, spot_px,
            entry_trailing, fee_usd, last_fund_ts, last_borrow_ts, last_perp, last_spot, status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'open')""",
            (base, s, f"{base}USDT", now, size, size / ask, ask, size / sbid, sbid, -ld, fee, now, now, ask, sbid))
        self.ev("open", perp=s, size=round(size), limit=why, tier=self.tier, trail_pct=round(ld, 3), perp_px=ask, spot_px=sbid,
                borrow_pct_day=round(rate_h * 2400, 3))

    def books(self, perp, spot):
        """((perp asks, perp bids), (spot asks, spot bids)) from live order books, or None (then touch fills)."""
        if not hasattr(self.api, "orderbook"): return None
        a, b = self.api.orderbook("linear", perp), self.api.orderbook("spot", spot)
        return (a, b) if a and b and all(a) and all(b) else None

    def mark(self, p, rows, pt, st, now):
        last_perp = f(pt.get("markPrice")) or f(pt.get("lastPrice")) or p["last_perp"]
        last_spot = f(st.get("lastPrice")) or p["last_spot"]
        fund, pos_settle = 0.0, False
        for t, r in rows:
            if t > (p["last_fund_ts"] or p["opened"]) and t <= now:
                usd = -r * p["perp_qty"] * last_perp
                if self.db.execute("INSERT OR IGNORE INTO funding VALUES (?,?,?,?)", (p["id"], t, r, usd)).rowcount:
                    fund += usd
                    pos_settle = pos_settle or r > 0
        last_t = max([t for t, _ in rows if t <= now] + [p["last_fund_ts"] or p["opened"]])
        rate_h = self.borrow_map.get(p["base"], (None, 0))[0]
        if rate_h is None: rate_h = self.c["BORROW_FALLBACK"] / 2400
        borrow = p["spot_qty"] * last_spot * rate_h * max(0.0, now - (p["last_borrow_ts"] or now)) / 3600
        self.db.execute("""UPDATE positions SET funding_usd=funding_usd+?, borrow_usd=borrow_usd+?, last_fund_ts=?,
            last_borrow_ts=?, last_perp=?, last_spot=? WHERE id=?""", (fund, borrow, last_t, now, last_perp, last_spot, p["id"]))
        ld = live_day(pt)
        # 12-05 Jerome: backtest exits on SETTLED funding only. sd = %/day the long earned over the last 24 h of
        # settlements (only those since entry while the position is younger than 24 h); nothing exits on funding or
        # borrow before the first settlement after entry.
        # 12-06 Jerome: exactly the backtest exit: at a settlement after entry, the long's 24 h trailing sum < exit.
        T, sd = trail_at(rows, now)
        if T is None or T <= p["opened"]: sd = None
        reason = ("borrow exceeds funding" if self.c.get("BORROW_GATE") and sd is not None and rate_h * 2400 >= sd else
                  "funding cooled" if sd is not None and sd < self.c["ENTRY"] * self.c["EXIT_FRAC"] else
                  "hold cap" if (now - p["opened"]) / 86400 >= self.c["CAP_DAYS"] else None)
        if reason:
            perp_x, spot_x = f(pt.get("bid1Price")) or last_perp, f(st.get("ask1Price")) or last_spot
            bk = self.books(p["perp"], p["spot"])
            if bk:                                   # close both legs at the book VWAP for the held quantities
                perp_x = walk_qty(bk[0][1], p["perp_qty"]) or bk[0][1][-1][0]
                spot_x = walk_qty(bk[1][0], p["spot_qty"]) or bk[1][0][-1][0]
            self.close(p["id"], reason, perp_x, spot_x, now,
                       None if sd is None else -sd)

    def close(self, pid, reason, perp_bid, spot_ask, now, tr=None):
        p = self.db.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        fee = p["fee_usd"] + self.fee_side(p["size_usd"])
        legs = p["perp_qty"] * (perp_bid - p["perp_px"]) + p["spot_qty"] * (p["spot_px"] - spot_ask)
        pnl = legs + p["funding_usd"] - p["borrow_usd"] - fee
        self.db.execute("INSERT OR REPLACE INTO blocked VALUES (?,?)", (p["perp"], now))   # no re-entry until it cools
        self.db.execute("""UPDATE positions SET status='closed', closed=?, exit_perp_px=?, exit_spot_px=?, fee_usd=?,
            pnl_usd=?, reason=? WHERE id=?""", (now, perp_bid, spot_ask, fee, pnl, reason, pid))
        self.ev("close", perp=p["perp"], reason=reason, days=round((now - p["opened"]) / 86400, 2), pnl=round(pnl, 2),
                pct=round(pnl / p["size_usd"] * 100, 2), funding=round(p["funding_usd"], 2), borrow=round(p["borrow_usd"], 2),
                legs=round(legs, 2), fees=round(fee, 2), trailing=None if tr is None else round(tr, 3))

    def unrealized(self, p, lin, spot):
        pp = f((lin.get(p["perp"]) or {}).get("markPrice")) or p["last_perp"]
        sp = f((spot.get(p["spot"]) or {}).get("lastPrice")) or p["last_spot"]
        return p["perp_qty"] * (pp - p["perp_px"]) + p["spot_qty"] * (p["spot_px"] - sp) + p["funding_usd"] - p["borrow_usd"] - p["fee_usd"]

    def equity(self, lin, spot, now):
        ops = self.open_pos()
        u = sum(self.unrealized(p, lin, spot) for p in ops)
        r = self.realized()
        self.db.execute("INSERT OR REPLACE INTO equity VALUES (?,?,?,?,?,?)",
                        (now, self.c["CAPITAL"] + r + u, r, u, len(ops), sum(p["size_usd"] for p in ops) * self.c["CAP_MULT"]))

    def report(self):
        e = self.db.execute("SELECT * FROM equity ORDER BY ts DESC LIMIT 1").fetchone()
        first = self.db.execute("SELECT MIN(ts) FROM equity").fetchone()[0]
        print(f"MZFq funding carry (paper), capital ${self.c['CAPITAL']:,.0f}, entry: settled 24 h funding sum >= {self.c['ENTRY']}%, "
              f"exit < {self.c['ENTRY']*self.c['EXIT_FRAC']}%, max ${self.c['MAX_USD']:,.0f}/event")
        sv, pv = self.volume30(time.time())
        nav_r = self.c["CAPITAL"] + self.realized()
        t = tier_from(nav_r, sv, pv) if self.c["VIP"] == "auto" else self.c["VIP"]
        print(f"assumed VIP tier {t} (NAV ${nav_r:,.0f}, 30 d spot vol ${sv:,.0f}, perp vol ${pv:,.0f}; "
              f"next tier at NAV ${next((v for v in ASSET_TIERS if v > nav_r), 0):,.0f} or spot ${next((v for v in SPOT_TIERS if v > sv), 0):,.0f} "
              f"or perp ${next((v for v in DERIV_TIERS if v > pv), 0):,.0f})")
        if e:
            days = max((e["ts"] - first) / 86400, 1e-9)
            print(f"NAV ${e['nav']:,.0f} ({(e['nav']/self.c['CAPITAL']-1)*100:+.2f}% over {days:.1f} d), realized ${e['realized']:+,.0f}, "
                  f"unrealized ${e['unrealized']:+,.0f}, {e['open_n']} open using ${e['used']:,.0f}, as of "
                  f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(e['ts']))}")
        print("\nopen:")
        for p in self.open_pos():
            print(f"  {p['perp']:16} {time.strftime('%m-%d %H:%M', time.gmtime(p['opened']))} ${p['size_usd']:>8,.0f} "
                  f"entry {p['entry_trailing']:+.2f}%/d funding ${p['funding_usd']:+,.0f} borrow ${p['borrow_usd']:,.0f} "
                  f"perp {p['perp_px']:.6g}->{p['last_perp']:.6g} spot {p['spot_px']:.6g}->{p['last_spot']:.6g}")
        cl = self.db.execute("SELECT * FROM positions WHERE status='closed' ORDER BY closed").fetchall()
        print(f"\nclosed: {len(cl)}" + (f", P&L ${sum(p['pnl_usd'] for p in cl):+,.0f}, mean {sum(p['pnl_usd']/p['size_usd'] for p in cl)/len(cl)*100:+.2f}%, "
                                         f"win {sum(p['pnl_usd']>0 for p in cl)/len(cl)*100:.0f}%" if cl else ""))
        for p in cl[-20:]:
            print(f"  {p['perp']:16} {(p['closed']-p['opened'])/86400:5.1f}d ${p['size_usd']:>8,.0f} P&L ${p['pnl_usd']:+9,.0f} "
                  f"({p['pnl_usd']/p['size_usd']*100:+.2f}%) funding ${p['funding_usd']:+,.0f} borrow ${p['borrow_usd']:,.0f} {p['reason']}")

def main(argv=None):
    cmd = (argv or sys.argv[1:] or ["report"])[0]
    b = Book(log=lambda *a: print(*a, flush=True))
    if cmd == "report":
        b.report(); return
    if cmd == "once":
        b.cycle(); b.report(); return
    if cmd == "run":
        b.ev("start", cfg=CFG)
        while True:
            t = time.time()
            try:
                b.cycle()
            except Exception as ex:  # keep the loop alive; the error is in the events table
                b.ev("error", err=f"{type(ex).__name__}: {ex}"[:300])
            time.sleep(max(5.0, CFG["POLL_S"] - (time.time() - t)))
    print(__doc__)

if __name__ == "__main__":
    main()
