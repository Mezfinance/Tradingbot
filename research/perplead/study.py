"""Does big on-chain flow in a Solana meme lead its perp? Event study + backtest. Read only, stdlib only.

    python3 research/perplead/study.py --universe universe.json --dex dex --perp perp [--coins WIF,POPCAT]

Inputs from fetch_dex.py (pool balance changes per tx) and fetch_perp.py (perp tapes + SOL 1 s).

Timing. A tx's blockTime is whole seconds, so each slot's time is estimated by a piecewise linear fit of
slot -> blockTime+0.5 (10 min pieces); the printed residual shows the fit (about 0.3 s is just the whole-second
rounding). t0 = the estimated slot time; the shred feed sees a swap during its slot, and the block lands
about 0.4-0.8 s later. blockTime itself can sit up to ~1 s off wall-clock time, so a lead shorter than ~1 s
cannot be resolved here: that needs the live recorder (same clock for shreds and exchange feeds).

Event = one slot whose net pool flow (buys - sells, USD, all fetched pools of the coin) is at least --thr.
Direction = sign of the net flow. For each event and venue:
  * curve: perp mid move in the flow's direction (bps). Positive offsets: the move from t0 to t0+o (what we
    could catch). Negative offsets: the move from t0+o to t0, i.e. what the perp had ALREADY moved in the
    flow's direction before the slot: large values there mean the perp led and the swap was catching up.
    Mid = average of the last taker-buy and taker-sell prices.
  * gap: DEX price just before the slot vs the perp mid at t0, minus its 10-min median (basis). A buy while the
    DEX was cheap vs the perp ('catch-up') is an arb closing a gap the perp opened; 'away' flow pushes the DEX
    further from the perp, the only case where the perp should follow.
  * backtest: enter at t0+L (L = latency after the slot starts) at the next taker trade on our side (pays the
    spread), exit at t0+H at the next taker trade on the other side; minus taker fees both ways and book
    impact at size S from universe.json's depth snapshot. One position per coin and venue at a time.
Cross-correlation of 1 s DEX and perp returns at lags -5..+5 s gives the overall lead/lag.
"""
import argparse
import bisect
import glob
import gzip
import json
import os
import statistics as st
from array import array
from collections import defaultdict

FEES = {"binance": 5.0, "bybit": 5.5}  # taker bps per side, base tier
OFFS = (-60, -30, -10, -5, -2, -1, -0.4, 0.4, 1, 2, 5, 10, 30, 60)


class Tape:
    def __init__(self, path, mult=1.0):
        self.t, self.p = array("d"), array("d")
        bt, bp, st_, sp = array("d"), array("d"), array("d"), array("d")
        with gzip.open(path, "rt") as f:
            for line in f:
                t, p, q, s = line.split(",")
                t, p = float(t) / 1000.0, float(p) / mult
                self.t.append(t)
                self.p.append(p)
                if s.strip() == "1":
                    bt.append(t); bp.append(p)
                elif s.strip() == "-1":
                    st_.append(t); sp.append(p)
        self.bt, self.bp, self.st, self.sp = bt, bp, st_, sp

    def last(self, t):
        i = bisect.bisect_right(self.t, t) - 1
        return self.p[i] if i >= 0 else None

    def mid(self, t):
        i = bisect.bisect_right(self.bt, t) - 1
        j = bisect.bisect_right(self.st, t) - 1
        if i < 0 or j < 0:
            return None
        return (self.bp[i] + self.sp[j]) / 2

    def next_fill(self, t, side, max_wait=5.0):
        """Price of the first taker trade on `side` (+1 we buy = a taker buy, -1 we sell) at or after t."""
        ts, ps = (self.bt, self.bp) if side > 0 else (self.st, self.sp)
        i = bisect.bisect_left(ts, t)
        if i >= len(ts) or ts[i] - t > max_wait:
            return None
        return ps[i]


class SlotClock:
    def __init__(self, pairs, piece_s=600):
        pairs = sorted(set(pairs))
        self.edges, self.fits = [], []
        i, res = 0, []
        while i < len(pairs):
            t_start = pairs[i][1]
            j = i
            while j < len(pairs) and pairs[j][1] < t_start + piece_s:
                j += 1
            chunk = pairs[i:j] if j - i >= 50 else pairs[max(0, j - 50):j]
            xs = [s for s, _ in chunk]
            ys = [b + 0.5 for _, b in chunk]
            mx, my = st.fmean(xs), st.fmean(ys)
            vx = sum((x - mx) ** 2 for x in xs)
            b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx if vx else 0.4
            a = my - b * mx
            self.edges.append(pairs[i][0])
            self.fits.append((a, b))
            res += [y - (a + b * x) for x, y in zip(xs, ys)]
            i = j
        self.resid = st.pstdev(res) if len(res) > 1 else float("nan")
        self.slope = st.median([b for _, b in self.fits])

    def __call__(self, slot):
        k = max(0, bisect.bisect_right(self.edges, slot) - 1)
        a, b = self.fits[k]
        return a + b * slot


def load_dex(dexdir, coin):
    rows, metas = [], []
    for mp in glob.glob(os.path.join(dexdir, f"{coin}-*.meta.json")):
        m = json.load(open(mp))
        if not m.get("vault_owner"):
            continue
        metas.append(m)
        with gzip.open(mp[:-len(".meta.json")] + ".jsonl.gz", "rt") as f:
            for line in f:
                slot, bt, pos, sig, payer, dm, dq, vm, vq = json.loads(line)
                if dm * dq < 0:  # a swap (opposite signs); same signs = liquidity add/remove
                    rows.append((slot, pos, bt, dm, dq, m["quote"], payer, m["pool"]))
    rows.sort()
    return rows, metas


def impact_bps(size, depth):
    """Average fill impact walking a book with cumulative USD depth {bps: usd} (linear between points)."""
    pts = [(0, 0.0)] + sorted((b, d) for b, d in depth.items() if d)
    for (b0, d0), (b1, d1) in zip(pts, pts[1:]):
        if size <= d1:
            lvl = b0 + (b1 - b0) * (size - d0) / (d1 - d0) if d1 > d0 else b1
            return lvl / 2
    b, d = pts[-1]
    return (b * size / d) / 2 if d else float("inf")


def summ(xs):
    if not xs:
        return "n=0"
    return (f"n={len(xs):5d} mean={st.fmean(xs):+7.1f} med={st.median(xs):+7.1f} "
            f"hit={sum(1 for x in xs if x > 0) / len(xs):4.0%}")


def corr(a, b):
    if len(a) < 30:
        return float("nan")
    ma, mb = st.fmean(a), st.fmean(b)
    va = sum((x - ma) ** 2 for x in a)
    vb = sum((y - mb) ** 2 for y in b)
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (va * vb) ** 0.5 if va and vb else float("nan")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="universe.json")
    ap.add_argument("--dex", default="dex")
    ap.add_argument("--perp", default="perp")
    ap.add_argument("--coins", default="")
    ap.add_argument("--thr", default="5000,10000,25000,50000,100000", help="slot net flow USD thresholds")
    ap.add_argument("--lat", default="0,0.2,0.4,1.0", help="entry latency after slot start, s")
    ap.add_argument("--hold", default="0.6,1,2,5,10,30,60", help="exit time after slot start, s (0.6 ~ landing)")
    ap.add_argument("--sizes", default="1000,5000,20000,50000,100000")
    ap.add_argument("--gap-bps", type=float, default=10.0, help="catch-up / away cut on the DEX-perp gap")
    ap.add_argument("--events-out", default="events.csv")
    a = ap.parse_args()
    uni = json.load(open(a.universe))["coins"]
    coins = a.coins.split(",") if a.coins else sorted({os.path.basename(p).split("-")[0]
                                                       for p in glob.glob(os.path.join(a.dex, "*.meta.json"))})
    thrs = [float(x) for x in a.thr.split(",")]
    lats = [float(x) for x in a.lat.split(",")]
    holds = [float(x) for x in a.hold.split(",")]
    sizes = [float(x) for x in a.sizes.split(",")]
    sol = Tape(os.path.join(a.perp, "binance-SOLUSDT.csv.gz"))

    dex = {c: load_dex(a.dex, c) for c in coins}
    clock = SlotClock([(r[0], r[2]) for c in coins for r in dex[c][0]])
    print(f"slot clock: {len(clock.fits)} pieces, median {clock.slope:.4f} s/slot, residual sd {clock.resid:.2f} s "
          f"(~0.29 = whole-second rounding only)")
    ev_f = open(a.events_out, "w")
    ev_f.write("coin,venue,slot,t0,dir,net_usd,gap_bps,dex_imp_bps," + ",".join(f"c{o}" for o in OFFS) + "\n")
    grand = defaultdict(list)  # (venue, thr, lat, hold, size) -> [net bps]
    for coin in coins:
        rows, metas = dex[coin]
        if not rows:
            print(f"\n== {coin}: no swaps")
            continue
        span_h = (max(m["to"] for m in metas) - min(m["from"] for m in metas)) / 3600
        # per-swap USD and price; per-slot net flow
        swaps = []  # (t0, slot, usd_signed, px_usd)
        for slot, pos, bt, dm, dq, quote, payer, pool in rows:
            t0 = clock(slot)
            q_usd = 1.0 if quote in ("USDC", "USDT") else sol.last(t0)
            if not q_usd:
                continue
            usd = dq * q_usd  # + = buy of the meme
            swaps.append((t0, slot, usd, abs(dq / dm) * q_usd))
        slots = defaultdict(lambda: [0.0, 0.0, None, None])  # slot -> [net, gross, first idx, last idx]
        for k, (t0, slot, usd, px) in enumerate(swaps):
            s = slots[slot]
            s[0] += usd
            s[1] += abs(usd)
            s[2] = k if s[2] is None else s[2]
            s[3] = k
        sizes_usd = sorted(abs(s[0]) for s in slots.values())
        pct = lambda q: sizes_usd[min(len(sizes_usd) - 1, int(q * len(sizes_usd)))]
        print(f"\n== {coin}: {len(swaps)} swaps in {len(slots)} slots over {span_h:.1f} h, pools: "
              + ", ".join(f"{m['pool'][:6]}({m['quote']})" for m in metas))
        print(f"   slot |net flow| p50 ${pct(.5):,.0f} p90 ${pct(.9):,.0f} p99 ${pct(.99):,.0f} max ${sizes_usd[-1]:,.0f};"
              + " slots/day >= " + ", ".join(f"${t/1e3:.0f}k: {sum(1 for x in sizes_usd if x >= t) / span_h * 24:.0f}"
                                            for t in thrs))
        tx_t = [s[0] for s in swaps]
        tx_px = [s[3] for s in swaps]
        for venue in ("binance", "bybit"):
            p = uni[coin]["perps"].get(venue)
            path = os.path.join(a.perp, f"{venue}-{p['symbol']}.csv.gz") if p else ""
            if not p or not os.path.exists(path):
                continue
            tape = Tape(path, p["mult"])
            depth_bid = {b: p.get(f"bid{b}", 0) for b in (10, 25, 50, 100)}
            depth_ask = {b: p.get(f"ask{b}", 0) for b in (10, 25, 50, 100)}
            print(f"  -- {venue} {p['symbol']}: {len(tape.t)} trades; spread {p.get('spread_bps')} bps, "
                  f"$ within 25 bps bid/ask {depth_bid[25]:,.0f}/{depth_ask[25]:,.0f}")
            # lead/lag on 1 s returns
            t_lo, t_hi = int(tx_t[0]) + 60, int(tx_t[-1]) - 60
            dpx, ppx = [], []
            for sec in range(t_lo, t_hi):
                i = bisect.bisect_right(tx_t, sec) - 1
                m = tape.mid(sec)
                dpx.append(tx_px[i] if i >= 0 else None)
                ppx.append(m)
            r = [(None if None in (dpx[i], dpx[i - 1], ppx[i], ppx[i - 1]) else
                  (dpx[i] / dpx[i - 1] - 1, ppx[i] / ppx[i - 1] - 1)) for i in range(1, len(dpx))]
            line = []
            for lag in range(-5, 6):  # corr(dex return at s, perp return at s+lag); lag>0 peak = DEX leads
                pairs = [(r[i][0], r[i + lag][1]) for i in range(max(0, -lag), len(r) - max(0, lag))
                         if r[i] and r[i + lag]]
                line.append(f"{lag:+d}:{corr([x for x, _ in pairs], [y for _, y in pairs]):+.2f}")
            print("     1 s return xcorr (lag>0 = DEX leads perp): " + " ".join(line))
            # every slot over the lowest threshold once; higher thresholds are subsets
            all_evs, gap_hist = [], []
            for slot, (net, gross, k0, k1) in sorted(slots.items()):
                if abs(net) < thrs[0] or k0 == 0:
                    continue
                t0 = swaps[k0][0]
                m0 = tape.mid(t0)
                if not m0:
                    continue
                d = 1 if net > 0 else -1
                pre_px = st.median(tx_px[max(0, k0 - 5):k0])
                gap = (pre_px / m0 - 1) * 1e4
                gap_hist.append((t0, gap))
                while gap_hist and gap_hist[0][0] < t0 - 600:
                    gap_hist.pop(0)
                base = st.median([g for _, g in gap_hist])  # basis: median gap over the last 10 min
                imp = d * (tx_px[k1] / pre_px - 1) * 1e4
                curve = {}
                for o in OFFS:
                    mo = tape.mid(t0 + o)
                    # after t0: move from t0 to t0+o; before t0: move from t0+o to t0 (already done when we see it)
                    curve[o] = (d * ((mo / m0 - 1) if o > 0 else (m0 / mo - 1)) * 1e4) if mo else None
                all_evs.append((t0, d, net, d * (gap - base), imp, curve))
                ev_f.write(f"{coin},{venue},{slot},{t0:.3f},{d},{net:.0f},{gap - base:.1f},{imp:.1f},"
                           + ",".join("" if curve[o] is None else f"{curve[o]:.1f}" for o in OFFS) + "\n")
            mid_t = (tx_t[0] + tx_t[-1]) / 2
            for thr in thrs:
                evs = [e for e in all_evs if abs(e[2]) >= thr]
                if not evs:
                    continue
                print(f"     events |net| >= ${thr:,.0f}: {len(evs)} ({len(evs) / span_h * 24:.0f}/day), "
                      f"DEX impact med {st.median([e[4] for e in evs]):+.0f} bps")
                for label, sel in (("all", lambda e: True),
                                   ("catch-up", lambda e: e[3] < -a.gap_bps),
                                   ("neutral", lambda e: -a.gap_bps <= e[3] <= a.gap_bps),
                                   ("away", lambda e: e[3] > a.gap_bps)):
                    sub = [e for e in evs if sel(e)]
                    if not sub:
                        continue
                    cells = []
                    for o in OFFS:
                        v = [e[5][o] for e in sub if e[5][o] is not None]
                        cells.append(f"{st.fmean(v):+5.1f}" if v else "   . ")
                    print(f"       {label:8} n={len(sub):4d} perp move (bps, flow dir; -o = done before t0) "
                          + " ".join(f"{o:+g}s:{c}" for o, c in zip(OFFS, cells)))
                # backtest
                for lat in lats:
                    for hold in holds:
                        if hold <= lat:
                            continue
                        busy_until, gross, gtimes = -1e18, [], []
                        for t0, d, net, gap, imp, curve in evs:
                            if t0 + lat < busy_until:
                                continue
                            pin = tape.next_fill(t0 + lat, d)
                            pout = tape.next_fill(t0 + hold, -d)
                            if not pin or not pout:
                                continue
                            busy_until = t0 + hold
                            gross.append(d * (pout / pin - 1) * 1e4)
                            gtimes.append(t0)
                        if not gross:
                            continue
                        for size in sizes:
                            cost = 2 * FEES[venue] + impact_bps(size, depth_ask) + impact_bps(size, depth_bid)
                            grand[(venue, thr, lat, hold, size)] += [g - cost for g in gross]
                            grand[(coin, venue, thr, lat, hold, size)] += [g - cost for g in gross]
                            for g, t in zip(gross, gtimes):
                                grand[(coin, venue, thr, lat, hold, size, "h1" if t < mid_t else "h2")].append(
                                    g - cost)
    ev_f.close()

    print("\n== BACKTEST net bps per trade after spread (taker fills), fees and impact; $/day across coins")
    days_total = None
    for coin in coins:
        m = dex[coin][1]
        if m:
            h = (max(x["to"] for x in m) - min(x["from"] for x in m)) / 86400
            days_total = h if days_total is None else max(days_total, h)
    best = []
    for key, v in grand.items():
        if len(key) != 5:
            continue
        venue, thr, lat, hold, size = key
        usd_day = sum(v) / 1e4 * size / days_total if days_total else 0
        best.append((usd_day, key, v))
    best.sort(key=lambda x: -x[0])
    for usd_day, (venue, thr, lat, hold, size), v in best[:25]:
        print(f"  {venue:8} thr ${thr/1e3:>4.0f}k lat {lat:.1f}s hold {hold:>4}s size ${size/1e3:>4.0f}k  "
              f"{summ(v)}  $/day {usd_day:+,.0f}")
    print("  per coin, and per half of the window (h1 = first half, h2 = second), for the top 3 cells:")
    for usd_day, (venue, thr, lat, hold, size), v in best[:3]:
        print(f"   {venue} thr ${thr/1e3:.0f}k lat {lat} hold {hold} size ${size/1e3:.0f}k")
        for coin in coins:
            cv = grand.get((coin, venue, thr, lat, hold, size))
            if cv:
                h1 = grand.get((coin, venue, thr, lat, hold, size, "h1")) or []
                h2 = grand.get((coin, venue, thr, lat, hold, size, "h2")) or []
                print(f"     {coin:9} {summ(cv)} | h1 {summ(h1)} | h2 {summ(h2)}")
    print("  (top 25 of", len(best), "cells; with this many cells the best one is partly luck: check it per coin "
          "and on a second window before trusting it)")
    print(f"\nwrote {a.events_out} (events at the lowest threshold, with their perp move curves)")


if __name__ == "__main__":
    main()
