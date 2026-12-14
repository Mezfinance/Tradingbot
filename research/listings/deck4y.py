"""Investor deck on the 4-year run (12-14, Jerome: 'run the deck with all three numbers'): one compact JSON with
everything the deck needs at 2x isolated margin (notional 10% of NAV, margin 2x notional; s1_capacity.replay lev 0.5):
  halves: per half-year trades / mean / median / win of the live four set + book return at full, 3/4, half edge ($300k B+G)
  curve:  month-end NAV ($k) of the $300k Bybit + Gate book at full / 3/4 / half edge, plus CAGR, net (continuous fees), DD, liqs
  cap:    sliding scale: Bybit + Gate (m 0.5) $20k/$100k/$300k, + Binance (m 1.5) $400k..$5M: gross / net_c / DD per edge
  sg/sn:  annualised Sharpe of monthly returns, gross / net of fees, 4% risk-free (12-14, Jerome: include Sharpe ratios)
Edge haircut and fees as deck_range.py. Writes OUT atomically and prints it.
Run (on s1y): python -u scripts/deck4y.py cex/s1_trades.json --out deck4y.json"""
import gzip, json, os, statistics, sys, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import s1_capacity as C
from s1_sizing import sets
from deck_range import fees_cont
from s1_halves import half_of, edge_paths
MARGIN = float(sys.argv[sys.argv.index("--margin") + 1]) if "--margin" in sys.argv else 2.0
C.W = C.W * MARGIN
H = 3600

def sharpe(nav0, navs, start, rf=0.04):
    """Annualised Sharpe of MONTHLY returns (month-end NAV, first month from nav0; rf = yearly risk-free, 4% by default (Jerome 12-14, ~US T-bills)),
    gross (book NAV) and net (same continuous fees as fees_cont: 40% above HWM every hourly update, 0.25% every 730.5 h)."""
    per = round(24 * 365.25 / 12); prev = nav0; net = nav0; hwm = nav0; g, n = {}, {}
    for i, v in enumerate(navs, 1):
        if prev <= 0: break
        net *= v / prev; prev = v
        if i % per == 0: net -= net * 0.0025
        if net > hwm: net -= 0.4 * (net - hwm); hwm = net
        k = time.strftime("%Y-%m", time.gmtime((start + i - 1) * H)); g[k] = v; n[k] = net
    f = (1 + rf) ** (1 / 12) - 1; out = []
    for ser in (g, n):
        v = [nav0] + list(ser.values()); r = [b / a - 1 for a, b in zip(v, v[1:]) if a > 0]
        out.append(round((statistics.mean(r) - f) / statistics.stdev(r) * 12 ** 0.5, 2) if len(r) > 2 and statistics.stdev(r) > 0 else None)
    return out

def run(tr, P, nav, m, start):
    r = C.replay(tr, P, nav, 1.0 / MARGIN, None, m, True)
    fc = fees_cont(r["navs"], nav)
    sg, sn = sharpe(nav, r["navs"], start)
    return r, dict(g=round(r["cagr"] * 100), n=round(((fc / nav) ** (1 / r["yrs"]) - 1) * 100), dd=round(r["dd"] * 100, 1), liq=r["liq"],
                   sg=sg, sn=sn)

def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--") and a != sys.argv[sys.argv.index("--out") + 1 if "--out" in sys.argv else 0]]
    path = args[0] if args else "cex/s1_trades.json"
    out = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else "deck4y.json"
    tr = sets(json.load((gzip.open if path.endswith(".gz") else open)(path, "rt")))["live four (now)"]
    P = C.prep(tr); E = {"full": P, "q3": edge_paths(P, 0.75), "half": edge_paths(P, 0.5)}
    res = {"margin": MARGIN, "n": len(tr), "from": time.strftime("%Y-%m-%d", time.gmtime(tr[0]["ts"])),
           "to": time.strftime("%Y-%m-%d", time.gmtime(tr[-1]["ts"])), "halves": {}, "curve": {}, "cap": {}}
    net = [t["net"] * 100 for t in tr]
    res["all"] = dict(mean=round(statistics.mean(net), 1), med=round(statistics.median(net), 1), win=round(sum(x > 0 for x in net) / len(net) * 100))
    start = min(int(t["ts"]) // H for t in tr)
    for lab, PP in E.items():
        r, s = run(tr, PP, 3e5, 0.5, start)
        by = {}; prev = 3e5
        for i, v in enumerate(r["navs"]):
            d = by.setdefault(half_of((start + i) * H), [prev, v]); d[1] = v; prev = v
        for h, (a, b) in by.items(): res["halves"].setdefault(h, {})[lab] = round((b / a - 1) * 100, 1)
        res["curve"][lab] = dict(s, yrs=round(r["yrs"], 2), end=round(r["fin"]), wm=round(r["wm"] * 100, 1),
                                 m=[[k, round(v / 1e3)] for k, v in r["months"].items()])
        print("curve", lab, s, file=sys.stderr, flush=True)
    g = {}
    for t in tr: g.setdefault(half_of(t["ts"]), []).append(t["net"] * 100)
    for h, x in g.items():
        res["halves"].setdefault(h, {}).update(n=len(x), mean=round(statistics.mean(x), 1), med=round(statistics.median(x), 1),
                                               win=round(sum(v > 0 for v in x) / len(x) * 100), worst=round(min(x), 1))
    for name, m, navs in (("bg", 0.5, (2e4, 1e5, 3e5)), ("bn", 1.5, (4e5, 5e5, 1e6, 1.5e6, 2e6, 5e6))):
        for nav in navs:
            row = {lab: run(tr, PP, nav, m, start)[1] for lab, PP in E.items()}
            res["cap"][f"{name}{int(nav / 1e3)}"] = row
            print("cap", name, int(nav), row, file=sys.stderr, flush=True)
            tmp = out + ".tmp"; open(tmp, "w").write(json.dumps(res, separators=(",", ":"))); os.replace(tmp, out)
    tmp = out + ".tmp"; open(tmp, "w").write(json.dumps(res, separators=(",", ":"))); os.replace(tmp, out)
    print(json.dumps(res, separators=(",", ":")))

if __name__ == "__main__":
    main()
