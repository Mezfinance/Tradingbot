"""Funding-carry study, step 3: price the hedge. For each Bybit event (same rule as backtest.py) whose hedge exists on
Bybit (positive: a Bybit spot market; negative: coin borrowable on Bybit spot margin now), read Bybit 1 h klines of the
perp and the spot over the hold and price the basis P&L (positive: short perp + long spot; negative: long perp + short
spot), plus capacity proxies at entry: perp open interest (USD) and spot 24 h turnover (USD) before entry, and the
Bybit borrow rate over the hold when BYBIT_API_KEY/SECRET are in env (signed read, fails soft).
Read only. Writes events to basis.jsonl and prints totals. Usage: python basis_check.py [--entry 1] [--exit 0.5]"""
import argparse, collections, hashlib, hmac, json, os, sqlite3, statistics as st, time, urllib.request
from urllib.parse import urlencode

ap = argparse.ArgumentParser()
ap.add_argument("--db", default="/data/carry/carry.db")
ap.add_argument("--entry", type=float, default=1.0); ap.add_argument("--exit", type=float, default=0.5)
ap.add_argument("--cap-days", type=float, default=30); ap.add_argument("--fee", type=float, default=0.25)
ap.add_argument("--borrow", type=float, default=0.14, help="%%/day used when no borrow history is returned")
ap.add_argument("--out", default="/data/carry/basis.jsonl")
a = ap.parse_args()
db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
spot = {b: s for v, b, s in db.execute("SELECT venue, base, symbol FROM spot WHERE venue='bybit'")}
borrow = {b for (b,) in db.execute("SELECT base FROM borrowable WHERE venue='bybit'")}
mult = {s: m for s, m in db.execute("SELECT symbol, mult FROM perps WHERE venue='bybit'")}
series = collections.defaultdict(list)
for b, s, t, r in db.execute("SELECT base, symbol, ts, rate FROM funding WHERE venue='bybit' ORDER BY symbol, ts"):
    series[(b, s)].append((t, r))

def trailing(rows):
    out, j, acc = [], 0, 0.0
    for t, r in rows:
        acc += r
        while rows[j][0] <= t - 86400: acc -= rows[j][1]; j += 1
        out.append(acc * 100)
    return out
ev, X, ef = [], a.entry, a.exit
for (b, s), rows in series.items():
    if len(rows) < 4: continue
    tr = trailing(rows); i = 1
    while i < len(rows):
        sgn = 1 if tr[i] >= X else -1 if tr[i] <= -X else 0
        if not sgn or rows[i][0] - rows[0][0] < 86400: i += 1; continue
        t0, got, k = rows[i][0], 0.0, i + 1
        while k < len(rows):
            got += sgn * rows[k][1] * 100
            if sgn * tr[k] < X * ef or rows[k][0] - t0 >= a.cap_days * 86400: break
            k += 1
        if k >= len(rows): break
        ok = (b in spot) if sgn > 0 else (b in borrow and b in spot)
        if ok: ev.append(dict(b=b, s=s, sgn=sgn, t0=t0, t1=rows[k][0], got=got, peak=max(abs(x) for x in tr[i:k + 1])))
        i = k + 1
        while i < len(rows) and sgn * tr[i] >= X * ef: i += 1
print(f"{len(ev)} hedgeable Bybit events at entry {X}%/d exit {ef}x ({sum(e['sgn']<0 for e in ev)} negative)", flush=True)

LAST = [0.0]
def get(url, params, headers=None):
    for k in range(4):
        w = LAST[0] + 0.12 - time.time()
        if w > 0: time.sleep(w)
        LAST[0] = time.time()
        try:
            return json.load(urllib.request.urlopen(urllib.request.Request(url + "?" + urlencode(params), headers=headers or {"User-Agent": "carry"}), timeout=25))
        except Exception:
            time.sleep(2 * 2 ** k)
    return None
def kl(cat, sym, t0, t1):
    out, end = {}, int(t1 * 1000) + 3600_000
    while True:
        d = get("https://api.bybit.com/v5/market/kline", {"category": cat, "symbol": sym, "interval": 60, "start": int(t0 * 1000), "end": end, "limit": 1000})
        rows = ((d or {}).get("result") or {}).get("list") or []
        for r in rows: out[int(r[0]) // 1000] = (float(r[1]), float(r[6]))  # open, turnover
        if len(rows) < 1000: return out
        end = min(int(r[0]) for r in rows) - 1
def at(k, t):
    h = int(t // 3600 * 3600)
    for d in range(0, 4 * 3600, 3600):
        if h + d in k: return k[h + d][0]
    return None
KEY, SEC = os.environ.get("BYBIT_API_KEY"), os.environ.get("BYBIT_API_SECRET")
def borrow_hist(coin, t0, t1):
    if not KEY or not SEC or time.time() - t0 > 180 * 86400: return None
    q = urlencode({"currency": coin, "startTime": int(t0 * 1000), "endTime": int(min(t1, t0 + 29 * 86400) * 1000)})
    ts = str(int(time.time() * 1000))
    sig = hmac.new(SEC.encode(), (ts + KEY + "5000" + q).encode(), hashlib.sha256).hexdigest()
    d = get("https://api.bybit.com/v5/spot-margin-trade/interest-rate-history", dict(x.split("=", 1) for x in q.split("&")),
            {"X-BAPI-API-KEY": KEY, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": "5000", "X-BAPI-SIGN": sig, "User-Agent": "carry"})
    r = [float(x["hourlyBorrowRate"]) for x in (((d or {}).get("result") or {}).get("list") or [])]
    return sum(r) / len(r) * 24 * 100 if r else None

res = []
with open(a.out, "w") as f:
    for n, e in enumerate(ev):
        pk = kl("linear", e["s"], e["t0"] - 86400, e["t1"])
        sk = kl("spot", spot[e["b"]], e["t0"] - 86400, e["t1"])
        p0, p1, s0, s1 = at(pk, e["t0"]), at(pk, e["t1"]), at(sk, e["t0"]), at(sk, e["t1"])
        if not all((p0, p1, s0, s1)):
            continue
        basis = e["sgn"] * ((s1 / s0 - 1) - (p1 / p0 - 1)) * 100  # pos: long spot short perp; neg: the reverse
        days = (e["t1"] - e["t0"]) / 86400
        bday = borrow_hist(e["b"], e["t0"], e["t1"]) if e["sgn"] < 0 else 0.0
        bcost = (bday if bday is not None else a.borrow) * days if e["sgn"] < 0 else 0.0
        spot_turn = sum(v[1] for t, v in sk.items() if e["t0"] - 86400 <= t < e["t0"])
        oi = get("https://api.bybit.com/v5/market/open-interest", {"category": "linear", "symbol": e["s"], "intervalTime": "1h", "startTime": int(e["t0"] * 1000) - 3600_000, "endTime": int(e["t0"] * 1000), "limit": 2})
        oil = ((oi or {}).get("result") or {}).get("list") or []
        oi_usd = float(oil[0]["openInterest"]) * p0 if oil else None
        r = dict(e, days=days, basis=basis, borrow_day=bday, net_fund=e["got"] - a.fee - bcost, net=e["got"] - a.fee - bcost + basis,
                 entry_gap=(p0 / s0 - 1) * 100, spot_turn24=spot_turn, oi_usd=oi_usd)
        res.append(r); f.write(json.dumps(r) + "\n")
        if n % 50 == 0: print(time.strftime("%H:%M:%S"), f"{n}/{len(ev)}", flush=True)

def show(lbl, e):
    if not e: print(f"  {lbl:26} n=0"); return
    m = lambda k: st.mean(x[k] for x in e); md = lambda k: st.median(x[k] for x in e)
    print(f"  {lbl:26} n={len(e):4} {len(e)/12:5.1f}/mo hold med {md('days'):4.1f}d  funding-net mean {m('net_fund'):+6.2f}% "
          f"basis mean {m('basis'):+6.2f}% med {md('basis'):+6.2f}%  TOTAL mean {m('net'):+6.2f}% med {md('net'):+6.2f}% "
          f"win {100*sum(x['net']>0 for x in e)/len(e):3.0f}%  spot turn24 med ${md('spot_turn24')/1e3:,.0f}k")
print("\n== hedged result (funding - fees - borrow + basis), 1 h opens at entry/exit")
for sg, nm in ((1, "pos (short perp/long spot)"), (-1, "neg (long perp/short spot)")):
    e = [x for x in res if x["sgn"] == sg]; show(nm, e)
    for lo, hi in ((0, 2), (2, 5), (5, 1e9)):
        show(f"   peak {lo:g}-{hi:g}%/d", [x for x in e if lo <= x["peak"] < hi])
bd = [x["borrow_day"] for x in res if x["sgn"] < 0 and x["borrow_day"] is not None]
print(f"\nborrow history returned for {len(bd)} negative events" + (f": %/day med {st.median(bd):.3f} p90 {sorted(bd)[int(.9*len(bd))]:.3f} max {max(bd):.3f}" if bd else ""))
oi = [x["oi_usd"] for x in res if x["oi_usd"]]
if oi: print(f"perp OI at entry: med ${st.median(oi)/1e6:.1f}M p25 ${sorted(oi)[len(oi)//4]/1e6:.1f}M")
print("\n== worst 10 by TOTAL")
for x in sorted(res, key=lambda x: x["net"])[:10]:
    print(f"  {time.strftime('%Y-%m-%d %H:%M', time.gmtime(x['t0']))} {x['b']:10} {'+' if x['sgn']>0 else '-'} {x['days']:5.1f}d funding {x['got']:+6.2f}% basis {x['basis']:+7.2f}% total {x['net']:+7.2f}%")
print("ALLDONE")
