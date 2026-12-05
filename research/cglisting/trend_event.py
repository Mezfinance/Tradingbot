"""Price after a hand-made pumpswap pool first shows up in an attention list (12-05, Jerome: "now let's look at
price movements after those listings"). Free, read-only on watch.db (run on the bot machine).

Events: the first time a pool's mint appears in a watch_lists list (default gecko:trending_5m, the only one with
volume: ~6k pools; also gecko:trending_1h, dex:token-profiles:latest, jup:trending_1h). Lists are polled (trending
every ~600 s, DexScreener ~120 s), so T = the poll that first saw it, up to one poll after the real listing.

Prices: GeckoTerminal 5-min candles stored in watch_pools.ohlcv ([ts, o, h, l, c, vol_usd], first ~25 h of the
pool, only for pools with >= $5k 24 h volume: a survivor-leaning sample, said in the header). Entry = open of the
first candle starting at or after T (so up to 5 min after we saw it). Exit at entry + H = close of the last candle
that ends by then (no candle = no trade = price unchanged). Mid prices, minus --cost-pct (1%) round trip.
Rug = -100% when the launch scorer's pulled_ts lands inside the hold (only scored pools have it, so the headline
rows are scored pools; 'all' rows can't see pulls on unscored pools and overstate).
Control: for each event, up to 3 pools that never appeared in that list, with a candle at the same pool age
(5-min bin) and a 15-min USD volume before entry within x2 of the event pool's, same entry/exit rule and pull rule.
The list effect = event - control. Halves by pool creation time.
Also the volume path: candle USD volume in 5-min bins from -15 to +60 min around entry, event vs control (median).

    python trend_event.py --db /data/watch.db [--lists gecko:trending_5m,...] [--holds 5,15,30,60,120]
"""
import argparse
import bisect
import json
import random
import sqlite3
from collections import defaultdict

BAR = 300


def med(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else float("nan")


def stat(xs):
    if not xs:
        return "n     0"
    return (f"n {len(xs):5d}  mean {100*sum(xs)/len(xs):+7.2f}%  med {100*med(xs):+7.2f}%  "
            f"win {100*sum(x > 0 for x in xs)/len(xs):3.0f}%")


class Candles:
    def __init__(self, rows, ct):
        rows = sorted(r for r in rows if r and len(r) >= 6 and r[4])
        self.ts = [float(r[0]) for r in rows]
        self.o = [float(r[1]) for r in rows]
        self.c = [float(r[4]) for r in rows]
        self.v = [float(r[5] or 0) for r in rows]
        self.ct = ct

    def entry(self, t):
        i = bisect.bisect_left(self.ts, t)
        return (i, self.ts[i], self.o[i]) if i < len(self.ts) else None

    def close_by(self, t, i0, p0):
        """close of the last candle ending by t (index >= i0), else p0."""
        j = bisect.bisect_right(self.ts, t - BAR) - 1
        return self.c[j] if j >= i0 else p0

    def vol(self, a, b):
        i, j = bisect.bisect_left(self.ts, a), bisect.bisect_left(self.ts, b)
        return sum(self.v[i:j])


def trade(C, t_in, i0, p0, H, pulled, cost):
    t_out = t_in + H * 60
    if C.ts and t_out > C.ts[-1] + BAR and t_out > C.ct + 25 * 3600:
        return None
    if pulled and t_in < pulled <= t_out:
        return -1.0
    p1 = C.close_by(t_out, i0, p0)
    return p1 / p0 - 1 - cost


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--lists", default="gecko:trending_5m,gecko:trending_1h,dex:token-profiles:latest,jup:trending_1h")
    ap.add_argument("--holds", default="5,15,30,60,120")
    ap.add_argument("--cost-pct", type=float, default=1.0)
    ap.add_argument("--controls", type=int, default=3)
    ap.add_argument("--max-cands", type=int, default=3000, help="control candidates kept per 5-min age bin")
    a = ap.parse_args(argv)
    holds = [int(x) for x in a.holds.split(",")]
    cost = a.cost_pct / 100
    lists = a.lists.split(",")
    con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)

    pulled = {p: t for p, t in con.execute("SELECT pool, pulled_ts FROM watch_launch_live")}
    by_mint, meta = {}, {}
    for pool, mint, ct in con.execute("SELECT pool, mint, created_ts FROM watch_pools WHERE dex='pumpswap'"):
        if mint and not mint.endswith("pump"):
            by_mint.setdefault(mint, pool)
            meta[pool] = ct
    print(f"hand-made pumpswap pools: {len(meta)}", flush=True)

    first = defaultdict(dict)
    want = set(lists)
    lo = min(meta.values()) - 60 if meta else 0
    for ts, lst, mint in con.execute("SELECT ts, list, mint FROM watch_lists WHERE ts >= ?", (lo,)):
        if lst in want and mint in by_mint:
            p = by_mint[mint]
            if ts >= meta[p] and (p not in first[lst] or ts < first[lst][p]):
                first[lst][p] = ts
    ever = set().union(*[set(d) for d in first.values()]) if first else set()

    candles = {}
    for pool, ohlcv in con.execute("SELECT pool, ohlcv FROM watch_pools WHERE dex='pumpswap' AND ohlcv IS NOT NULL "
                                   "AND ohlcv != '[]'"):
        if pool not in meta:
            continue
        try:
            rows = json.loads(ohlcv)
        except ValueError:
            continue
        C = Candles(rows, meta[pool])
        if len(C.ts) >= 2:
            candles[pool] = C
    print(f"pools with 5-min candles (24 h volume >= $5k): {len(candles)}; scored by the launch scorer: "
          f"{sum(1 for p in candles if p in pulled)}", flush=True)
    halfcut = med([meta[p] for p in candles]) if candles else 0

    for lst in lists:
        ev = {p: t for p, t in first.get(lst, {}).items() if p in candles}
        print(f"\n=================== {lst}: {len(first.get(lst, {}))} pools listed, {len(ev)} with candles ===")
        if not ev:
            continue
        ages = sorted(t - meta[p] for p, t in ev.items())
        print(f"pool age when first seen in the list: p10 {ages[len(ages)//10]:.0f} s, med {med(ages):.0f} s, "
              f"p90 {ages[9*len(ages)//10]:.0f} s")
        # event entries
        entries = {}
        for p, t in ev.items():
            C = candles[p]
            e = C.entry(t)
            if e is None or e[2] <= 0:
                continue
            i0, t_in, p0 = e
            entries[p] = (i0, t_in, p0, int((t_in - C.ct) // BAR), C.vol(t_in - 900, t_in))
        bins = {x[3] for x in entries.values()}
        # control index: age bin -> [(vol15, pool, i0, t_in, p0)] over pools never in this list
        idx, seen_n = defaultdict(list), defaultdict(int)
        rng = random.Random(1)
        for p, C in candles.items():
            if p in first.get(lst, {}):
                continue
            for i, ts in enumerate(C.ts):
                b = int((ts - C.ct) // BAR)
                if b in bins and C.o[i] > 0:
                    seen_n[b] += 1          # reservoir: at most --max-cands candidates per age bin (RAM)
                    item = (C.vol(ts - 900, ts), p, i, ts, C.o[i])
                    if len(idx[b]) < a.max_cands:
                        idx[b].append(item)
                    else:
                        j = rng.randrange(seen_n[b])
                        if j < a.max_cands:
                            idx[b][j] = item
        for b in idx:
            idx[b].sort()
        res = defaultdict(lambda: defaultdict(list))   # (group, H) -> {'ev','ctl'} lists
        volpath = {"ev": defaultdict(list), "ctl": defaultdict(list)}
        nctl = 0
        for p, (i0, t_in, p0, b, v15) in entries.items():
            C = candles[p]
            pl = pulled.get(p)
            scored = p in pulled
            half = "early" if meta[p] <= halfcut else "late"
            cand = idx.get(b, [])
            k = bisect.bisect_left(cand, (v15,))
            pick = []
            lo_, hi_ = k - 1, k
            while len(pick) < a.controls and (lo_ >= 0 or hi_ < len(cand)):
                for j in (hi_, lo_):
                    if 0 <= j < len(cand) and len(pick) < a.controls:
                        cv = cand[j][0]
                        if (v15 <= 0 and cv <= 0) or (v15 > 0 and v15 / 2 <= cv <= v15 * 2):
                            if (cand[j][1] in pulled) == scored:
                                pick.append(cand[j])
                lo_ -= 1
                hi_ += 1
                if hi_ - k > 200:
                    break
            nctl += len(pick)
            for r in range(-3, 13):
                volpath["ev"][r].append(C.vol(t_in + r * BAR, t_in + (r + 1) * BAR))
                for c in pick:
                    Cc = candles[c[1]]
                    volpath["ctl"][r].append(Cc.vol(c[3] + r * BAR, c[3] + (r + 1) * BAR))
            for H in holds:
                x = trade(C, t_in, i0, p0, H, pl, cost)
                cx = [trade(candles[c[1]], c[3], c[2], c[4], H, pulled.get(c[1]), cost) for c in pick]
                cx = [y for y in cx if y is not None]
                if x is None:
                    continue
                for g in ("all", "scored" if scored else "unscored", f"scored-{half}" if scored else None):
                    if g:
                        res[(g, H)]["ev"].append(x)
                        res[(g, H)]["ctl"] += cx
                        res[(g, H)]["trap"].append(x == -1.0)
        print(f"entries with a candle after T: {len(entries)}; controls picked: {nctl}")
        print("volume around entry (median USD per 5-min bar): bin  event  control  ratio")
        for r in range(-3, 13):
            e_, c_ = med(volpath["ev"][r]), med(volpath["ctl"][r])
            print(f"   {r*5:+4d}..{(r+1)*5:+4d} min  {e_:10.0f} {c_:10.0f}  {e_/c_ if c_ else float('nan'):6.2f}")
        print(f"returns (mid, {a.cost_pct:.1f}% RT, pull inside hold = -100%; 'scored' rows are the honest ones):")
        for g in ("scored", "scored-early", "scored-late", "unscored", "all"):
            for H in holds:
                d = res.get((g, H))
                if not d or not d["ev"]:
                    continue
                cx = d["ctl"]
                print(f"  {g:13s} H{H:4d}m  {stat(d['ev'])}  pulls {sum(d['trap']):3d}  | ctrl n {len(cx):5d} "
                      f"mean {100*sum(cx)/max(1,len(cx)):+7.2f}% med {100*med(cx):+7.2f}%")
    print("\ndone")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
