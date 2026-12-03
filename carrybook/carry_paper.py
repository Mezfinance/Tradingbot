"""MZFq funding-carry PAPER book (no orders, no keys). Its own book, separate from the shortbook.
Negative-funding carry on Bybit: when a USDT perp's trailing 24 h funding sum is <= -ENTRY %/day and the coin is
borrowable on Bybit spot margin, paper-open long perp (at the ask) + borrow-and-sell spot (at the bid), equal USD.
Each poll books every new funding settlement (long receives -rate x perp notional), accrues borrow at Bybit's public
hourly rate for the VIP level, and exits at once when the latest settlement is positive, when the borrow rate
(%/day) reaches the latest settlement's funding income (%/day), when the trailing 24 h sum rises above
-ENTRY x EXIT_FRAC, or after CAP_DAYS
(perp at the bid, spot bought back at the ask). Fees: FEE % round trip on the size, half at each end.
Size = min(MAX_USD, TURN_FRAC x spot 24 h turnover, OI_FRAC x perp OI, max borrow x spot bid, free capital / CAP_MULT).
Single file, stdlib only, so it runs on shortbook-paper beside the shortbook without a deploy:
  python carry_paper.py run      # loop forever (POLL_S)
  python carry_paper.py once     # one cycle, prints what it did
  python carry_paper.py report   # open + closed positions, NAV
Env (all optional): CARRY_DB=/data/carry/paper.db CARRY_CAPITAL=100000 CARRY_MAX_USD=20000 CARRY_TURN_FRAC=0.02
CARRY_OI_FRAC=0.05 CARRY_CAP_MULT=2 CARRY_ENTRY=2 CARRY_EXIT_FRAC=0.5 CARRY_FEE=0.25 CARRY_CAP_DAYS=30
CARRY_POLL_S=300 CARRY_BORROW_FALLBACK=0.44 (%/day) CARRY_VIP="No VIP" CARRY_MIN_USD=500 CARRY_COOLDOWN_H=6
After any close the perp is blocked until its trailing sum has cooled above the exit level AND COOLDOWN_H has passed
(the backtest's re-arm rule); entry also needs the latest settlement's funding per day above the borrow rate."""
from __future__ import annotations
import json, os, sqlite3, sys, time, urllib.request
from urllib.parse import urlencode

E = os.environ
def _e(k, d): return type(d)(E.get("CARRY_" + k, d))
CFG = dict(DB=_e("DB", "/data/carry/paper.db"), CAPITAL=_e("CAPITAL", 100000.0), MAX_USD=_e("MAX_USD", 20000.0),
           TURN_FRAC=_e("TURN_FRAC", 0.02), OI_FRAC=_e("OI_FRAC", 0.05), CAP_MULT=_e("CAP_MULT", 2.0),
           ENTRY=_e("ENTRY", 2.0), EXIT_FRAC=_e("EXIT_FRAC", 0.5), FEE=_e("FEE", 0.25), CAP_DAYS=_e("CAP_DAYS", 30.0),
           POLL_S=_e("POLL_S", 300.0), BORROW_FALLBACK=_e("BORROW_FALLBACK", 0.44), VIP=_e("VIP", "No VIP"),
           MIN_USD=_e("MIN_USD", 500.0), COOLDOWN_H=_e("COOLDOWN_H", 6.0))
API = "https://api.bybit.com"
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
    def tickers(self, cat):
        r = self.get("/v5/market/tickers", {"category": cat})
        return {t["symbol"]: t for t in (r or {}).get("list") or []} if r is not None else None
    def borrow(self, vip):
        """coin -> (hourly rate, max borrow qty per account) at the VIP level, for borrowable coins."""
        r = self.get("/v5/spot-margin-trade/data", {})
        out = {}
        for lvl in (r or {}).get("vipCoinList") or []:
            if lvl.get("vipLevel") != vip: continue
            for c in lvl.get("list") or []:
                if c.get("borrowable"):
                    out[c["currency"]] = (f(c.get("hourlyBorrowRate"), 0.0), f(c.get("maxBorrowingAmount"), 0.0))
        return out if r is not None else None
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

    def ev(self, kind, **d):
        self.db.execute("INSERT INTO events VALUES (?,?,?)", (self.now(), kind, json.dumps(d)))
        self.log(time.strftime("%m-%d %H:%M:%S", time.gmtime(self.now())), kind, json.dumps(d))

    def open_pos(self):
        return self.db.execute("SELECT * FROM positions WHERE status='open'").fetchall()

    def realized(self):
        return self.db.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM positions WHERE status='closed'").fetchone()[0]

    def cycle(self):
        now = self.now()
        if now - self.ref_ts > 3600 or not self.perp_map:
            pm, bm = self.api.perps(), self.api.borrow(self.c["VIP"])
            if pm: self.perp_map = pm
            if bm is not None: self.borrow_map = bm
            self.ref_ts = now
        lin, spot = self.api.tickers("linear"), self.api.tickers("spot")
        if not lin or not spot:
            self.ev("skip", why="tickers unavailable"); return
        held = {p["perp"]: p for p in self.open_pos()}
        # candidates: held perps + any perp whose current predicted rate is extreme enough to matter
        cands = set(held) | {r[0] for r in self.db.execute("SELECT perp FROM blocked")}  # blocked ones too, to re-arm
        for s, t in lin.items():
            r, ih = f(t.get("fundingRate")), f(t.get("fundingIntervalHour"), 8.0) or 8.0
            if s in self.perp_map and r is not None and r * 100 * 24 / ih <= -self.c["ENTRY"] / 2:
                cands.add(s)
        for s in sorted(cands):
            rows = self.api.funding(s, now - 26 * 3600 if s not in held else min(now - 26 * 3600, held[s]["last_fund_ts"] or now))
            if rows is None: continue
            tr = trailing(rows, now)
            base = self.perp_map.get(s) or (held[s]["base"] if s in held else None)
            pt, st = lin.get(s) or {}, spot.get(f"{base}USDT") or {}
            if s in held:
                self.mark(held[s], rows, tr, pt, st, now)
            else:
                blk = self.db.execute("SELECT since FROM blocked WHERE perp=?", (s,)).fetchone()
                if blk and tr > -self.c["ENTRY"] * self.c["EXIT_FRAC"] and now - blk[0] >= self.c["COOLDOWN_H"] * 3600:
                    self.db.execute("DELETE FROM blocked WHERE perp=?", (s,)); blk = None   # cooled: re-armed
                if tr <= -self.c["ENTRY"] and not blk:
                    self.try_open(s, base, tr, pt, st, now, rows)
        self.equity(lin, spot, now)

    def try_open(self, s, base, tr, pt, st, now, rows=()):
        if base not in self.borrow_map or not st:
            self.ev("pass", perp=s, trailing=round(tr, 3), why="no spot" if not st else "not borrowable"); return
        ask, sbid = f(pt.get("ask1Price")) or f(pt.get("lastPrice")), f(st.get("bid1Price")) or f(st.get("lastPrice"))
        if not ask or not sbid:
            return
        rate_h, max_qty = self.borrow_map[base]
        fd = fund_day(rows, now, pt)   # same test as the exit: the latest settlement's funding per day
        if fd is None or rate_h * 2400 >= fd:
            self.ev("pass", perp=s, trailing=round(tr, 3), why=f"borrow {rate_h*2400:.2f}%/d >= latest funding "
                    f"{'n/a' if fd is None else f'{fd:.2f}'}%/d"); return
        used = sum(p["size_usd"] for p in self.open_pos()) * self.c["CAP_MULT"]
        nav = self.c["CAPITAL"] + self.realized()
        lims = {"max": self.c["MAX_USD"], "turnover": self.c["TURN_FRAC"] * (f(st.get("turnover24h"), 0) or 0),
                "oi": self.c["OI_FRAC"] * (f(pt.get("openInterestValue"), 0) or 0), "borrow": max_qty * sbid if max_qty else 0,
                "capital": max(0.0, nav - used) / self.c["CAP_MULT"]}
        size, why = min((v, k) for k, v in lims.items())
        if size < self.c["MIN_USD"]:
            self.ev("pass", perp=s, trailing=round(tr, 3), why=f"size ${size:,.0f} limited by {why}"); return
        fee = size * self.c["FEE"] / 200
        self.db.execute("""INSERT INTO positions (base, perp, spot, opened, size_usd, perp_qty, perp_px, spot_qty, spot_px,
            entry_trailing, fee_usd, last_fund_ts, last_borrow_ts, last_perp, last_spot, status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'open')""",
            (base, s, f"{base}USDT", now, size, size / ask, ask, size / sbid, sbid, tr, fee, now, now, ask, sbid))
        self.ev("open", perp=s, size=round(size), limit=why, trailing=round(tr, 3), perp_px=ask, spot_px=sbid,
                borrow_pct_day=round(rate_h * 2400, 3))

    def mark(self, p, rows, tr, pt, st, now):
        last_perp = f(pt.get("markPrice")) or f(pt.get("lastPrice")) or p["last_perp"]
        last_spot = f(st.get("lastPrice")) or p["last_spot"]
        fund = 0.0
        for t, r in rows:
            if t > (p["last_fund_ts"] or p["opened"]) and t <= now:
                usd = -r * p["perp_qty"] * last_perp
                if self.db.execute("INSERT OR IGNORE INTO funding VALUES (?,?,?,?)", (p["id"], t, r, usd)).rowcount:
                    fund += usd
        last_t = max([t for t, _ in rows if t <= now] + [p["last_fund_ts"] or p["opened"]])
        rate_h = self.borrow_map.get(p["base"], (None, 0))[0]
        if rate_h is None: rate_h = self.c["BORROW_FALLBACK"] / 2400
        borrow = p["spot_qty"] * last_spot * rate_h * max(0.0, now - (p["last_borrow_ts"] or now)) / 3600
        self.db.execute("""UPDATE positions SET funding_usd=funding_usd+?, borrow_usd=borrow_usd+?, last_fund_ts=?,
            last_borrow_ts=?, last_perp=?, last_spot=? WHERE id=?""", (fund, borrow, last_t, now, last_perp, last_spot, p["id"]))
        held_d = (now - p["opened"]) / 86400
        settled = [(t, r) for t, r in rows if t <= now]
        last_rate = settled[-1][1] if settled else None
        fdd = fund_day(rows, now, pt)
        borrow_day = rate_h * 2400
        reason = ("funding turned positive" if last_rate is not None and last_rate > 0 else
                  "borrow exceeds funding" if fdd is not None and borrow_day >= fdd else
                  "funding cooled" if tr > -self.c["ENTRY"] * self.c["EXIT_FRAC"] else
                  "hold cap" if held_d >= self.c["CAP_DAYS"] else None)
        if reason:
            self.close(p["id"], reason, f(pt.get("bid1Price")) or last_perp, f(st.get("ask1Price")) or last_spot, now, tr)

    def close(self, pid, reason, perp_bid, spot_ask, now, tr=None):
        p = self.db.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        fee = p["fee_usd"] + p["size_usd"] * self.c["FEE"] / 200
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
        print(f"MZFq funding carry (paper), capital ${self.c['CAPITAL']:,.0f}, entry <= -{self.c['ENTRY']}%/d, "
              f"exit above -{self.c['ENTRY']*self.c['EXIT_FRAC']}%/d, max ${self.c['MAX_USD']:,.0f}/event")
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
