"""Funding-carry study, step 2: backtest on /data/carry/carry.db (from fetch_funding.py). Read only.
An event starts at the settlement where the trailing 24 h funding sum crosses the entry threshold (|sum| >= X %/day).
We enter right after that settlement and receive every later settlement (sign-adjusted: positive funding = long spot +
short perp, negative = long perp + borrow-and-sell spot) until the trailing 24 h sum falls below the exit level
(same sign), or the hold cap. Net = funding received - round-trip fees (both legs) - borrow (negative side only).
Basis moves of the hedge are not priced here (step 3 checks them on the event coins).
Usage: python backtest.py [DB] [--venue bybit] [--fee 0.25] [--borrow 0.14] [--cap-days 30]"""
import argparse, collections, sqlite3, statistics as st, time

ap = argparse.ArgumentParser()
ap.add_argument("db", nargs="?", default="/data/carry/carry.db")
ap.add_argument("--venue", default="bybit", help="bybit | binance | gate | all")
ap.add_argument("--fee", type=float, default=0.25, help="round trip, both legs, %% of notional")
ap.add_argument("--borrow", type=float, default=0.14, help="spot borrow %%/day (negative side)")
ap.add_argument("--cap-days", type=float, default=30)
ap.add_argument("--entries", default="0.1,0.2,0.3,0.5,1,2", help="entry thresholds, %%/day (trailing 24 h sum)")
ap.add_argument("--exits", default="0.5,0.25,0", help="exit level as a fraction of the entry threshold")
ap.add_argument("--hedge-filter", action="store_true", help="positive needs a spot market on the venue; negative needs Bybit borrowable now")
ap.add_argument("--top", type=int, default=15, help="list the N biggest events of the main cell")
a = ap.parse_args()
db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
venues = ["bybit", "binance", "gate"] if a.venue == "all" else [a.venue]
spot = {(v, b) for v, b in db.execute("SELECT venue, base FROM spot")}
borrow = {b for (b,) in db.execute("SELECT base FROM borrowable WHERE venue='bybit'")}

series = collections.defaultdict(list)
for v, b, s, t, r in db.execute("SELECT venue, base, symbol, ts, rate FROM funding WHERE venue IN (%s) ORDER BY venue, symbol, ts" % ",".join("?" * len(venues)), venues):
    series[(v, b, s)].append((t, r))
tmin = min(x[0][0] for x in series.values()); tmax = max(x[-1][0] for x in series.values())
months = (tmax - tmin) / (30.44 * 86400)
print(f"{len(series)} perps on {','.join(venues)}, {time.strftime('%Y-%m-%d', time.gmtime(tmin))} -> {time.strftime('%Y-%m-%d', time.gmtime(tmax))} ({months:.1f} months)")
print(f"costs: fee {a.fee}% round trip, borrow {a.borrow}%/day on the negative side, hold cap {a.cap_days} d; basis not priced\n")

def trailing(rows):
    """rows sorted [(ts, rate)] -> list of trailing 24 h sums (%), aligned."""
    out, j, acc = [], 0, 0.0
    for i, (t, r) in enumerate(rows):
        acc += r
        while rows[j][0] <= t - 86400:
            acc -= rows[j][1]; j += 1
        out.append(acc * 100)
    return out

def events(X, exit_frac):
    ev = []
    for (v, b, s), rows in series.items():
        if len(rows) < 4: continue
        tr = trailing(rows); i = 1
        while i < len(rows):
            sgn = 1 if tr[i] >= X else -1 if tr[i] <= -X else 0
            if not sgn or (rows[i][0] - rows[0][0] < 86400):  # need a full 24 h of history
                i += 1; continue
            if a.hedge_filter and ((sgn > 0 and (v, b) not in spot) or (sgn < 0 and b not in borrow)):
                i += 1; continue
            t0, got, k, n = rows[i][0], 0.0, i + 1, 0
            while k < len(rows):
                got += sgn * rows[k][1] * 100; n += 1
                if sgn * tr[k] < X * exit_frac or rows[k][0] - t0 >= a.cap_days * 86400: break
                k += 1
            if k >= len(rows): break  # still open at the end of data: leave out
            days = (rows[k][0] - t0) / 86400
            net = got - a.fee - (a.borrow * days if sgn < 0 else 0)
            peak = max(abs(x) for x in tr[i:k + 1])
            ev.append(dict(v=v, b=b, sgn=sgn, t0=t0, days=days, n=n, got=got, net=net, peak=peak, entry=tr[i]))
            i = k + 1
            while i < len(rows) and sgn * tr[i] >= X * exit_frac: i += 1  # re-arm only after it cools
    return ev

def line(lbl, e):
    if not e:
        print(f"  {lbl:22} n=0"); return
    nets = [x["net"] for x in e]; d = [x["days"] for x in e]
    print(f"  {lbl:22} n={len(e):4} {len(e)/months:5.1f}/mo  hold med {st.median(d):5.1f}d p90 {sorted(d)[int(.9*len(d))]:5.1f}d  "
          f"funding med {st.median(x['got'] for x in e):+6.2f}%  net mean {st.mean(nets):+6.2f}% med {st.median(nets):+6.2f}%  "
          f"win {100*sum(x>0 for x in nets)/len(nets):3.0f}%  sum/mo {sum(nets)/months:+7.1f}%")

main = None
for ef in [float(x) for x in a.exits.split(",")]:
    print(f"== exit when trailing 24 h falls below {ef:g} x entry")
    for X in [float(x) for x in a.entries.split(",")]:
        ev = events(X, ef)
        for sg, nm in ((1, "pos (short perp)"), (-1, "neg (long perp)")):
            line(f">= {X:g}%/d {nm}", [x for x in ev if x["sgn"] == sg])
        if X == 0.5 and ef == 0.5: main = ev
    print()

if main:
    print("== persistence at entry 0.5%/d, exit 0.5x: how long the funding stays extreme (days), by peak trailing 24 h")
    for lo, hi in ((0.5, 1), (1, 2), (2, 5), (5, 1e9)):
        e = [x for x in main if lo <= x["peak"] < hi]
        if e: line(f"peak {lo:g}-{hi:g}%/d", e)
    print("\n== by month (entry 0.5, exit 0.5x), both sides: events / net sum %")
    bym = collections.defaultdict(list)
    for x in main: bym[time.strftime("%Y-%m", time.gmtime(x["t0"]))].append(x["net"])
    for m in sorted(bym): print(f"  {m}  n={len(bym[m]):3}  net sum {sum(bym[m]):+7.1f}%  mean {st.mean(bym[m]):+5.2f}%")
    print(f"\n== biggest {a.top} events (entry 0.5, exit 0.5x)")
    for x in sorted(main, key=lambda x: -x["net"])[:a.top]:
        hed = ("spot" if (x["v"], x["b"]) in spot else "NO-SPOT") if x["sgn"] > 0 else ("borrow" if x["b"] in borrow else "NO-BORROW")
        print(f"  {time.strftime('%Y-%m-%d %H:%M', time.gmtime(x['t0']))} {x['v']:7} {x['b']:12} {'+' if x['sgn']>0 else '-'} "
              f"{x['days']:5.1f}d funding {x['got']:+6.2f}% net {x['net']:+6.2f}% peak {x['peak']:.2f}%/d hedge {hed}")
    print(f"\n== worst {min(a.top, 10)} events")
    for x in sorted(main, key=lambda x: x["net"])[:min(a.top, 10)]:
        print(f"  {time.strftime('%Y-%m-%d %H:%M', time.gmtime(x['t0']))} {x['v']:7} {x['b']:12} {'+' if x['sgn']>0 else '-'} "
              f"{x['days']:5.1f}d funding {x['got']:+6.2f}% net {x['net']:+6.2f}%")
