"""Read-only borrow + depth logger beside the carry paper book (12-12, Jerome). Never places orders, never changes
the book. Question: would Binance spot (margin borrow) + the Bybit perp hedge carry more size than Bybit spot?

Every POLL_S (300) it picks the coins the book is looking at: open positions plus every open/pass event with a
`trail` in the last 15 min (incl. 'no spot' / 'not borrowable' passes, where Binance may still have a market), and
logs one row per coin to /data/carry/borrowlog.jsonl:
  bybit:   inv = /v5/spot-margin-trade/flexible-available-inventory (signed; = min(platform lendable, our account's
           remaining limit, tier limit)), max = /v5/spot-margin-trade/max-borrowable (signed, collateral-limited),
           vip_cap + rate %/d = the public VIP table the paper book uses (an account CAP, not proof of supply),
           spot depth $ (spot-only round trip <= SLIP %), route depth $ (Bybit perp + Bybit spot, the book's test)
  binance: inv = /sapi/v1/margin/available-inventory (platform pool, signed), max = /sapi/v1/margin/maxBorrowable
           (cross, collateral-limited), rate %/d = next-hourly-interest-rate x 24, spot depth $ and route depth $
           (Bybit perp + Binance spot)
  usd = coin amounts x spot mid. A borrow figure capped by our small accounts reads as 'at least'; 0 = empty.
Keys: Bybit from env BYBIT_API_KEY/BYBIT_API_SECRET (the shortbook's) or /data/carry/.bykey; Binance READ-ONLY key
from /data/carry/.bnkey (two lines: key, secret). Missing keys -> those columns are null, the rest still logs.
  python borrow_log.py probe [COIN ...]   one pass, printed (no file write)
  python borrow_log.py run                loop (POLL_S), appends borrowlog.jsonl
  python borrow_log.py summary            per coin: Bybit vs Binance usable size (min of borrow and depth)
  python borrow_log.py stop               stops the loop (matches only 'borrow_log.py run')"""
from __future__ import annotations
import hashlib, hmac, json, os, signal, sqlite3, statistics as st, sys, time, urllib.error, urllib.request
from urllib.parse import urlencode

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import carry_paper as cp  # noqa: E402

E = os.environ
DIR = E.get("BLOG_DIR", "/data/carry")
OUT = os.path.join(DIR, "borrowlog.jsonl")
POLL_S = float(E.get("BLOG_POLL_S", 300))
SLIP = float(E.get("BLOG_SLIP", 0.5))
HI = float(E.get("BLOG_HI", 200000))
LOOKBACK_S = 900


def _get(url, headers=None):
    """-> (json or None, error text). 15 s socket timeout; errors never echo headers."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "carry-borrowlog", **(headers or {})})
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode()), ""
    except urllib.error.HTTPError as e:
        try: body = e.read().decode()[:160]
        except Exception: body = ""
        return None, f"HTTP {e.code} {body}"
    except Exception as e:  # noqa: BLE001
        return None, type(e).__name__


def _keyfile(name):
    try:
        k, s = [x.strip() for x in open(os.path.join(DIR, name)).read().split("\n")[:2]]
        return (k, s) if k and s else None
    except Exception:
        return None


class Bybit:
    def __init__(self):
        k, s = E.get("BYBIT_API_KEY", ""), E.get("BYBIT_API_SECRET", "")
        self.keys = (k, s) if k and s else _keyfile(".bykey")

    def signed(self, path, params):
        if not self.keys: return None, "no key"
        k, s = self.keys
        qs, ts, rw = urlencode(params), str(int(time.time() * 1000)), "10000"
        sig = hmac.new(s.encode(), (ts + k + rw + qs).encode(), hashlib.sha256).hexdigest()
        d, err = _get(f"{cp.API}{path}?{qs}", {"X-BAPI-API-KEY": k, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": rw,
                                               "X-BAPI-SIGN": sig})
        if d is None: return None, err
        if d.get("retCode") != 0: return None, f"ret {d.get('retCode')} {str(d.get('retMsg'))[:80]}"
        return d.get("result") or {}, ""

    def inv(self, coin):
        r, e = self.signed("/v5/spot-margin-trade/flexible-available-inventory", {"currency": coin})
        return (cp.f((r or {}).get("availableInventory")), e)

    def maxb(self, coin):
        r, e = self.signed("/v5/spot-margin-trade/max-borrowable", {"currency": coin})
        return (cp.f((r or {}).get("maxLoan")), e)


class Binance:
    HOST = "https://api.binance.com"

    def __init__(self):
        self.keys = _keyfile(".bnkey")

    def signed(self, path, params):
        if not self.keys: return None, "no key"
        k, s = self.keys
        q = dict(params, timestamp=int(time.time() * 1000), recvWindow=10000)
        qs = urlencode(q)
        qs += "&signature=" + hmac.new(s.encode(), qs.encode(), hashlib.sha256).hexdigest()
        return _get(f"{self.HOST}{path}?{qs}", {"X-MBX-APIKEY": k})

    def inventory(self):
        d, e = self.signed("/sapi/v1/margin/available-inventory", {"type": "MARGIN"})
        return ((d or {}).get("assets") or {}), e

    def maxb(self, coin):
        d, e = self.signed("/sapi/v1/margin/maxBorrowable", {"asset": coin})
        return cp.f((d or {}).get("amount")), e

    def rates(self, coins):
        d, e = self.signed("/sapi/v1/margin/next-hourly-interest-rate", {"assets": ",".join(coins), "isIsolated": "FALSE"})
        out = {}
        for x in d or []:
            r = cp.f(x.get("nextHourlyInterestRate"))
            if r is not None: out[x.get("asset")] = r * 24 * 100
        return out, e

    def book(self, sym):
        d, e = _get(f"{self.HOST}/api/v3/depth?symbol={sym}&limit=1000")
        if not d or not d.get("asks"): return None, e or "no book"
        return ([(float(p), float(q)) for p, q in d["asks"]], [(float(p), float(q)) for p, q in d["bids"]]), ""


def spot_cap(book, slip=SLIP, hi=HI):
    """Largest $ whose spot-only round trip (sell into bids, buy back asks) costs <= slip % beyond the touch."""
    if not book or not book[0] or not book[1]: return 0.0
    sa, sb = book

    def cost(x):
        a, b = cp.walk_usd(sb, x), cp.walk_usd(sa, x)
        if a is None or b is None: return None
        return (1 - a[1] / sb[0][0]) * 100 + (b[1] / sa[0][0] - 1) * 100
    ok = lambda x: (lambda v: v is not None and v <= slip)(cost(x))
    if ok(hi): return hi
    lo = 0.0
    for _ in range(30):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if ok(mid) else (lo, mid)
    return lo


def route_cap(perp, spot):
    if not perp or not spot or not all(perp) or not all(spot): return 0.0
    return cp.depth_cap((perp, spot), HI, SLIP)


def candidates(dbpath, now):
    """{perp: why} = open positions + open/pass events with a trail in the last LOOKBACK_S."""
    out = {}
    try:
        db = sqlite3.connect(f"file:{dbpath}?mode=ro", uri=True)
        for (perp,) in db.execute("SELECT perp FROM positions WHERE status='open'"):
            out[perp] = "open"
        for kind, data in db.execute("SELECT kind, data FROM events WHERE ts >= ? AND kind IN ('open','pass')",
                                     (now - LOOKBACK_S,)):
            d = json.loads(data)
            if "trail" in d or "trail_pct" in d:
                out.setdefault(d.get("perp"), kind if kind == "open" else f"pass: {d.get('why', '')}"[:60])
        db.close()
    except Exception as e:  # noqa: BLE001
        print("candidates error", type(e).__name__, e, flush=True)
    out.pop(None, None)
    return out


def snapshot(perps, by=None, bn=None, pub=None):
    """One row per perp. perps = {perp: why}."""
    by, bn, pub = by or Bybit(), bn or Binance(), pub or cp.Bybit()
    perp_map = pub.perps() or {}
    levels = pub.borrow_levels() or {}
    byn = {cp.level_num(k): v for k, v in levels.items()}
    vip = byn.get(1) or byn.get(0) or {}   # the book models VIP 1 at $100k capital
    bninv, bninv_e = bn.inventory()
    coins = sorted({perp_map.get(p) or cp.norm(p.replace("USDT", "")) for p in perps})
    bnrate, bnrate_e = bn.rates(coins) if coins else ({}, "")
    rows, now = [], time.time()
    for p, why in perps.items():
        c = perp_map.get(p) or cp.norm(p.replace("USDT", ""))
        pb = pub.orderbook("linear", p)
        ys = pub.orderbook("spot", f"{c}USDT")
        ns, ns_e = bn.book(f"{c}USDT")
        mid_y = (ys[0][0][0] + ys[1][0][0]) / 2 if ys and all(ys) else None
        mid_n = (ns[0][0][0] + ns[1][0][0]) / 2 if ns and all(ns) else None
        mid = mid_y or mid_n
        usd = lambda q: None if q is None or mid is None else round(q * mid)
        yi, yi_e = by.inv(c)
        ym, ym_e = by.maxb(c)
        nm, nm_e = bn.maxb(c)
        ni = cp.f(bninv.get(c)) if bninv else None
        rate_h, cap_q = vip.get(c, (None, None))
        rows.append(dict(
            ts=round(now), perp=p, coin=c, why=why,
            bybit=dict(spot=bool(ys and all(ys)), inv=yi, inv_usd=usd(yi), max=ym, max_usd=usd(ym),
                       vip_cap=cap_q, vip_cap_usd=usd(cap_q), rate_pd=None if rate_h is None else round(rate_h * 2400, 4),
                       spot_depth=round(spot_cap(ys)), route_depth=round(route_cap(pb, ys)),
                       err=";".join(x for x in (yi_e, ym_e) if x) or None),
            binance=dict(spot=bool(ns), inv=ni, inv_usd=usd(ni), max=nm, max_usd=usd(nm),
                         rate_pd=None if bnrate.get(c) is None else round(bnrate[c], 4),
                         spot_depth=round(spot_cap(ns)), route_depth=round(route_cap(pb, ns)),
                         gap_pct=None if not (mid_y and mid_n) else round((mid_n / mid_y - 1) * 100, 3),
                         err=";".join(x for x in (bninv_e, bnrate_e, nm_e, ns_e) if x) or None)))
    return rows


def usable(side):
    """$ the route could actually short: min(borrow pool $, route depth $). None if the pool is unknown."""
    if not side.get("spot"): return 0
    b = side.get("inv_usd")
    return None if b is None else min(b, side.get("route_depth") or 0)


def summary(path=OUT):
    by = {}
    for line in open(path):
        try: r = json.loads(line)
        except Exception: continue
        by.setdefault(r["coin"], []).append(r)
    if not by: print("no rows yet"); return
    t0 = min(r["ts"] for v in by.values() for r in v); t1 = max(r["ts"] for v in by.values() for r in v)
    print(f"borrow log {time.strftime('%m-%d %H:%M', time.gmtime(t0))} -> {time.strftime('%m-%d %H:%M', time.gmtime(t1))} UTC,"
          f" {sum(len(v) for v in by.values())} rows, {len(by)} coins. $ = medians over rows; usable = min(pool, route depth)")
    print(f"{'coin':10} {'rows':>4} | {'BYBIT pool$':>11} {'vipcap$':>8} {'depth$':>7} {'usable$':>8} {'rate%/d':>7} |"
          f" {'BINANCE pool$':>13} {'depth$':>7} {'usable$':>8} {'rate%/d':>7} {'gap%':>6} | bn>by")
    med = lambda xs: None if not [x for x in xs if x is not None] else st.median([x for x in xs if x is not None])
    fmt = lambda x, w: f"{'-' if x is None else f'{x:,.0f}':>{w}}"
    fp = lambda x, w: f"{'-' if x is None else f'{x:.2f}':>{w}}"
    tot = [0, 0]
    for c, v in sorted(by.items(), key=lambda kv: -len(kv[1])):
        Y, N = [r["bybit"] for r in v], [r["binance"] for r in v]
        uy, un = [usable(x) for x in Y], [usable(x) for x in N]
        wins = sum(1 for a, b in zip(uy, un) if b is not None and (a or 0) < b)
        tot[0] += wins; tot[1] += len(v)
        print(f"{c:10} {len(v):>4} | {fmt(med([x['inv_usd'] for x in Y]), 11)} {fmt(med([x['vip_cap_usd'] for x in Y]), 8)}"
              f" {fmt(med([x['route_depth'] for x in Y]), 7)} {fmt(med(uy), 8)} {fp(med([x['rate_pd'] for x in Y]), 7)} |"
              f" {fmt(med([x['inv_usd'] for x in N]), 13)} {fmt(med([x['route_depth'] for x in N]), 7)} {fmt(med(un), 8)}"
              f" {fp(med([x['rate_pd'] for x in N]), 7)} {fp(med([x['gap_pct'] for x in N]), 6)} | {wins}/{len(v)}")
    print(f"\nBinance route usable > Bybit route usable in {tot[0]} of {tot[1]} rows")
    errs = {}
    for v in by.values():
        for r in v:
            for side in ("bybit", "binance"):
                e = r[side].get("err")
                if e: errs[f"{side}: {e[:70]}"] = errs.get(f"{side}: {e[:70]}", 0) + 1
    if errs:
        print("errors:"); [print(f"  {n:>5}  {k}") for k, n in sorted(errs.items(), key=lambda kv: -kv[1])[:8]]


def _alarm(*_): raise TimeoutError("cycle over 240 s")


def run():
    signal.signal(signal.SIGALRM, _alarm)
    by, bn, pub = Bybit(), Binance(), cp.Bybit()
    print(time.strftime("%m-%d %H:%M:%S"), "start", json.dumps(dict(poll=POLL_S, slip=SLIP, bybit_key=bool(by.keys),
                                                                    binance_key=bool(bn.keys))), flush=True)
    while True:
        t = time.time()
        signal.alarm(240)
        try:
            perps = candidates(os.path.join(DIR, "paper.db"), t)
            rows = snapshot(perps, by, bn, pub) if perps else []
            with open(OUT, "a") as f:
                for r in rows: f.write(json.dumps(r) + "\n")
            print(time.strftime("%m-%d %H:%M:%S"), "logged", len(rows), ",".join(r["coin"] for r in rows), flush=True)
        except Exception as e:  # noqa: BLE001
            print(time.strftime("%m-%d %H:%M:%S"), "error", f"{type(e).__name__}: {e}"[:200], flush=True)
        finally:
            signal.alarm(0)
        time.sleep(max(5.0, POLL_S - (time.time() - t)))


def stop():
    n = 0
    for p in os.listdir("/proc"):
        if not p.isdigit() or int(p) == os.getpid(): continue
        try: c = open(f"/proc/{p}/cmdline").read()
        except Exception: continue
        if "borrow_log.py\x00run" in c:
            os.kill(int(p), signal.SIGTERM); n += 1
    print(f"stopped {n}")


def main(argv=None):
    a = argv if argv is not None else sys.argv[1:]
    cmd = a[0] if a else "summary"
    if cmd == "probe":
        perps = {f"{c.upper()}USDT": "probe" for c in a[1:]} or candidates(os.path.join(DIR, "paper.db"), time.time())
        by, bn = Bybit(), Binance()
        print(f"keys: bybit {'yes' if by.keys else 'NO'}, binance {'yes' if bn.keys else 'NO'}; coins: {', '.join(perps) or 'none'}")
        for r in snapshot(perps, by, bn):
            print(json.dumps(r))
    elif cmd == "run": run()
    elif cmd == "summary": summary()
    elif cmd == "stop": stop()
    else: print(__doc__)


if __name__ == "__main__":
    main()
