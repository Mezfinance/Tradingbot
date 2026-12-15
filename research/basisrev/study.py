"""Perp-spot gap reversion + cross-venue gap study, step 2: backtest on fetch.py's 1m bars (read only, numpy).

Pairs per base: PS-same (perp vs spot on one venue), PP-x (perp vs perp across venues), SS-x (spot vs spot across
venues, needs coins pre-held on both), PS-x (perp on one venue vs spot on another).
Gap g = ln(A/B) on minutes where both legs traded >= --min-bar-usd. Deviation d = g - trailing mean of g over the
previous --base-min minutes (a lasting basis, e.g. from funding, is not a signal). Rule: when |d| >= X at a close
(and the previous traded minute agrees when --persist 1), short the rich leg / long the cheap one at the close
--lag minutes later; exit when d is back within X*ef or after H minutes, filled --lag minutes later.
Net per trade = gap change - taker fees (both legs, open+close, venue VIP 0 x --fee-mult) - spread (each leg's
half spread from the order-book snapshots, open+close) + funding settled on the perp legs while held - borrow on a
short spot leg (--borrow-pd %/day). Size per pair = largest USD whose four-side book walk beyond the touch costs
<= --slip-cap % (median over snapshots), capped at --max-usd; $/day uses that size. One position per pair.
Walk-forward: the grid cell with the best mean on one time half (n >= --min-n) is read on the other half.

Caveats: closes are last prints (up to ~59 s apart between legs), so thin pairs show fake gaps; the 1-minute lag
and --min-bar-usd cut that but do not remove it. Books are today's. This is a screen: step 3 is a live
bid/ask capture on the flagged pairs.

    python study.py --dir /tmp/br [--procs 4] [--kinds PS-same,PP-x,SS-x,PS-x] > study.out
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import time
from collections import defaultdict
from multiprocessing import Pool

import numpy as np

XS = [0.25, 0.5, 1.0, 2.0, 3.0, 5.0]   # % deviation to enter
HS = [10, 60, 240, 1440]               # max hold, minutes
EFS = [0.0, 0.5]                       # exit when |d| <= X * ef
GRID = [(x, h, e) for x in XS for h in HS for e in EFS]
A = None   # args, set in workers


# ------------------------------------------------------------------ books -> half spread + size cap per market
def walk(levels, usd):
    """beyond-touch slippage fraction of filling `usd` on one side (levels best first), None if the book is too thin."""
    if not levels:
        return None
    top, got, cost = levels[0][0], 0.0, 0.0
    for p, q in levels:
        take = min(q, (usd - cost) / p)
        got += take
        cost += take * p
        if cost >= usd - 1e-9:
            return abs(cost / got / top - 1)
    return None


SIZES = [250, 500, 1000, 2000, 5000, 10000, 20000, 50000, 100000, 250000]


def book_stats(path):
    """{(market, symbol): {"hs": median half spread, "slip": {size: median slippage per side (max of bid/ask)}}}"""
    acc = defaultdict(lambda: {"hs": [], "slip": defaultdict(list)})
    if not path or not os.path.exists(path):
        return {}
    try:
        fh = gzip.open(path, "rt")
        for ln in fh:
            try:
                r = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            b, a = r.get("b") or [], r.get("a") or []
            if not b or not a:
                continue
            k = acc[(r["m"], r["s"])]
            k["hs"].append((a[0][0] / b[0][0] - 1) / 2)
            for s in SIZES:
                wb, wa = walk(b, s), walk(a, s)
                k["slip"][s].append(max(wb, wa) if wb is not None and wa is not None else 1.0)
    except (EOFError, OSError):
        pass
    return {k: {"hs": float(np.median(v["hs"])), "slip": {s: float(np.median(x)) for s, x in v["slip"].items()}}
            for k, v in acc.items()}


def size_cap(sa, sb, cap, max_usd):
    """largest grid size where open+close walks on both legs (4 sides) cost <= cap (fraction)."""
    if not sa or not sb:
        return 0.0
    best = 0.0
    for s in SIZES:
        if s > max_usd:
            break
        tot = 2 * (sa["slip"].get(s, 1.0) + sb["slip"].get(s, 1.0))
        if tot <= cap:
            best = s
        else:
            break
    return float(best)


# ------------------------------------------------------------------ series helpers
def load(path):
    with gzip.open(path, "rt") as fh:
        r = json.load(fh)
    c = np.array([np.nan if x is None else x for x in r["c"]], dtype=float)
    q = np.array(r["q"], dtype=float)
    return r, c, q


def trailing(x, w, minfrac=0.1):
    """causal trailing mean and std of x (NaN skipped) over the w points BEFORE each index."""
    v = ~np.isnan(x)
    xs = np.where(v, x, 0.0)
    S = np.concatenate([[0.0], np.cumsum(xs)])
    S2 = np.concatenate([[0.0], np.cumsum(xs * xs)])
    N = np.concatenate([[0], np.cumsum(v)])
    idx = np.arange(len(x))
    lo = np.maximum(idx - w, 0)
    n = N[idx] - N[lo]
    s = S[idx] - S[lo]
    s2 = S2[idx] - S2[lo]
    with np.errstate(invalid="ignore", divide="ignore"):
        m = s / n
        sd = np.sqrt(np.maximum(s2 / n - m * m, 0))
    bad = n < max(5, w * minfrac)
    m[bad] = np.nan
    sd[bad] = np.nan
    return m, sd


def half_life(d):
    a, b = d[:-1], d[1:]
    ok = ~np.isnan(a) & ~np.isnan(b)
    if ok.sum() < 200:
        return None
    a, b = a[ok], b[ok]
    phi = float(np.dot(a - a.mean(), b - b.mean()) / max(1e-18, np.dot(a - a.mean(), a - a.mean())))
    if phi <= 0:
        return 0.5
    if phi >= 1:
        return None
    return math.log(0.5) / math.log(phi)


def fund_sum(fund, t0, t1):
    return sum(r for t, r in fund if t0 < t <= t1)


def fund_now(fund, t):
    last = None
    for ts, r in fund:
        if ts <= t:
            last = r
        else:
            break
    return last


def kind_of(ma, mb):
    va, vb = ma.split("_")[0], mb.split("_")[0]
    pa, pb = ma.endswith("perp"), mb.endswith("perp")
    if va == vb:
        return "PS-same" if pa != pb else None
    if pa and pb:
        return "PP-x"
    if not pa and not pb:
        return "SS-x"
    return "PS-x"


# ------------------------------------------------------------------ per base
def do_base(job):
    """cells None = every grid cell, aggregated; {kind: ci} = those cells only, every trade row kept."""
    base, mks, cells = job
    a = A
    ser = []
    for m in mks:
        try:
            r, c, q = load(m["path"])
        except Exception:  # noqa: BLE001
            continue
        ser.append((m, r, c, q))
    trades, pstats = [], []
    for i in range(len(ser)):
        for j in range(i + 1, len(ser)):
            (ma, ra, ca, qa), (mb, rb, cb, qb) = ser[i], ser[j]
            if ma["m"].endswith("spot") and mb["m"].endswith("perp"):   # A = perp where there is one
                (ma, ra, ca, qa), (mb, rb, cb, qb) = (mb, rb, cb, qb), (ma, ra, ca, qa)
            k = kind_of(ma["m"], mb["m"])
            if k is None or k not in a.kinds or ra["t0"] != rb["t0"] or len(ca) != len(cb):
                continue
            va = ma["m"].split("_")[0]
            if a.venues and (va not in a.venues or mb["m"].split("_")[0] not in a.venues):
                continue
            if a.by_venue and k == "PS-same":
                k = f"PS-same:{va}"
            if cells is not None and k not in cells:
                continue
            res = do_pair(base, k, ma, ra, ca, qa, mb, rb, cb, qb, None if cells is None else [cells[k]])
            if res:
                trades += res[0]
                if cells is None:
                    pstats.append(res[1])
    if cells is None:   # aggregate here: (kind, ci, half) -> arrays of net, gross, fund, usd, hold
        agg = defaultdict(list)
        for r in trades:
            agg[(r[0], r[1], r[2])].append((r[3], r[4], r[5], r[3] * r[6], r[7]))
        return {k: np.array(v, dtype=np.float64) for k, v in agg.items()}, pstats
    return trades, pstats


def do_pair(base, kind, ma, ra, ca, qa, mb, rb, cb, qb, only=None):
    a = A
    n = len(ca)
    t0 = ra["t0"]
    ok = ~np.isnan(ca) & ~np.isnan(cb) & (qa >= a.min_bar_usd) & (qb >= a.min_bar_usd) & (ca > 0) & (cb > 0)
    if ok.sum() < 1440:
        return None
    g = np.full(n, np.nan)
    g[ok] = np.log(ca[ok] / cb[ok])
    base_m, sd = trailing(g, a.base_min)
    d = g - base_m
    vd = ~np.isnan(d)
    if vd.sum() < 720:
        return None
    ad = np.abs(d[vd])
    hl = half_life(d)
    # thinner leg's trailing 24 h USD volume, newly listed flag (first traded bar after day 2 of the window)
    qmin = np.minimum(np.convolve(qa, np.ones(1440), "full")[:n], np.convolve(qb, np.ones(1440), "full")[:n])
    first = min(int(np.argmax(qa > 0)), int(np.argmax(qb > 0)))
    newf = 1 if max(int(np.argmax(qa > 0)), int(np.argmax(qb > 0))) > 2 * 1440 else 0
    fa, fb = ra.get("fund") or [], rb.get("fund") or []
    fee = 2 * (ma["fee"] + mb["fee"]) * a.fee_mult
    sa, sb = ma.get("book"), mb.get("book")
    hs = (sa["hs"] if sa else ma["hs_tk"]) + (sb["hs"] if sb else mb["hs_tk"])
    spread = 2 * hs if not math.isnan(hs) else 0.01
    cap = size_cap(sa, sb, a.slip_cap / 100, a.max_usd)
    if (not sa or not sb) and a.flat_usd:
        cap = min(a.flat_usd, a.max_usd)  # no order books yet: fixed size for $/day (no depth check)
    half_idx = n // 2
    name = f"{base} {ma['m']}/{mb['m']}"
    borrow_ok_a = base in a.borrow.get(ma["m"].split("_")[0], ())
    borrow_ok_b = base in a.borrow.get(mb["m"].split("_")[0], ())
    pst = {"kind": kind, "name": name, "n": int(vd.sum()), "med": float(np.median(ad)) * 100,
           "p99": float(np.percentile(ad, 99)) * 100, "gt05": float((ad >= 0.005).mean()), "gt1": float((ad >= 0.01).mean()),
           "hl": hl, "cap": cap, "spread": spread * 100, "fee": fee * 100, "lvl": float(np.nanmedian(g)) * 100}
    valid_idx = np.nonzero(vd)[0]
    out = []

    def nxt(t):
        """first valid index in [t, t+3]."""
        p = np.searchsorted(valid_idx, t)
        if p < len(valid_idx) and valid_idx[p] <= t + 3:
            return int(valid_idx[p])
        return None

    for ci, (X, H, EF) in enumerate(GRID):
        if only is not None and ci not in only:
            continue
        x = X / 100
        sig = np.nonzero(vd & (np.abs(np.nan_to_num(d)) >= x))[0]
        if not len(sig):
            continue
        if a.persist:
            prev_pos = np.searchsorted(valid_idx, sig) - 1
            keep = prev_pos >= 0
            pv = valid_idx[np.maximum(prev_pos, 0)]
            keep &= (np.sign(d[pv]) == np.sign(d[sig])) & (np.abs(np.nan_to_num(d[pv])) >= x)
            sig = sig[keep]
        pos = 0
        for t in sig:
            if t < pos:
                continue
            e = nxt(t + a.lag)
            if e is None:
                continue
            s = 1.0 if d[t] > 0 else -1.0   # +1: A rich -> short A, long B
            lo = np.searchsorted(valid_idx, e + 1)
            hi = np.searchsorted(valid_idx, e + H, side="right")
            seg = valid_idx[lo:hi]
            u = None
            if len(seg):
                hit = np.nonzero(s * d[seg] <= x * EF)[0]
                u = int(seg[hit[0]]) if len(hit) else int(seg[-1])
            if u is None:
                pos = e + 1
                continue
            xi = nxt(u + a.lag) or u
            gain = -s * (g[xi] - g[e])
            te, tx = t0 + e * 60, t0 + xi * 60
            pa_, pb_ = -s, s   # position signs of legs A and B
            fund = 0.0
            if ma["m"].endswith("perp"):
                fund += -pa_ * fund_sum(fa, te, tx)
            if mb["m"].endswith("perp"):
                fund += -pb_ * fund_sum(fb, te, tx)
            borrow, needs = 0.0, 0
            hold_d = (tx - te) / 86400
            if ma["m"].endswith("spot") and pa_ < 0:
                needs = 1 if borrow_ok_a else 2
            if mb["m"].endswith("spot") and pb_ < 0:
                needs = max(needs, 1 if borrow_ok_b else 2)
            if a.side == "long-spot" and (needs or kind in ("PP-x", "SS-x")):
                continue   # one-sided book: only spot-cheap trades (buy spot, short the perp), no borrow
            if a.side == "short-spot" and not needs:
                continue
            if needs and kind != "SS-x":
                borrow = a.borrow_pd / 100 * hold_d
            net = gain - fee - spread + fund - borrow
            # entry features
            z = abs(d[t]) / sd[t] if sd[t] and not np.isnan(sd[t]) and sd[t] > 0 else 0.0
            fr = None
            if ma["m"].endswith("perp"):
                fr = fund_now(fa, te)
            # funding agrees with the gap: perp rich and funding >= 0 (longs paying) or perp cheap and funding < 0
            fal = -1 if fr is None else (1 if (s > 0) == (fr >= 0) else 0)
            out.append((kind, ci, int(e >= half_idx), float(net), float(gain), float(fund), cap,
                        (xi - e), float(z), fal, float(qmin[t]), newf, name, needs, int(e), int(xi)))
            pos = xi + 1
    return out, pst


# ------------------------------------------------------------------ report
def summ(rows, days):
    if not rows:
        return None
    net = np.array([r[3] for r in rows]) * 100
    usd = np.array([r[3] * r[6] for r in rows])
    return {"n": len(rows), "pd": len(rows) / days, "win": float((net > 0).mean() * 100), "mean": float(net.mean()),
            "med": float(np.median(net)), "usd_d": float(usd.sum() / days), "hold": float(np.median([r[7] for r in rows])),
            "gross": float(np.mean([r[4] for r in rows]) * 100), "fund": float(np.mean([r[5] for r in rows]) * 100)}


def fmt(s):
    if not s:
        return "     -"
    return (f"n {s['n']:6d} {s['pd']:7.1f}/d win {s['win']:5.1f}% mean {s['mean']:+7.3f}% med {s['med']:+7.3f}% "
            f"gross {s['gross']:+7.3f}% fund {s['fund']:+6.3f}% hold {s['hold']:5.0f}m ${s['usd_d']:>10,.0f}/d")


def concurrent_usd(rows):
    ev = []
    for r in rows:
        ev.append((r[14], r[6]))
        ev.append((r[15] + 1, -r[6]))
    ev.sort()
    cur = peak = 0.0
    for _, x in ev:
        cur += x
        peak = max(peak, cur)
    return peak


def main():
    global A
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="/tmp/br")
    ap.add_argument("--kinds", default="PS-same,PP-x,SS-x,PS-x")
    ap.add_argument("--procs", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--min-bar-usd", type=float, default=500, help="both legs must trade this much in the minute")
    ap.add_argument("--base-min", type=int, default=1440, help="trailing window for the gap's normal level")
    ap.add_argument("--lag", type=int, default=1, help="minutes from signal close to fill")
    ap.add_argument("--persist", type=int, default=1)
    ap.add_argument("--fee-mult", type=float, default=1.0, help="x VIP 0 taker fee (0.5 ~ maker on both legs)")
    ap.add_argument("--borrow-pd", type=float, default=0.44, help="%%/day borrow on a short spot leg (carry study median)")
    ap.add_argument("--slip-cap", type=float, default=0.5, help="%% of size the 4-side book walk may cost")
    ap.add_argument("--max-usd", type=float, default=100_000)
    ap.add_argument("--flat-usd", type=float, default=0, help="size for pairs with no book snapshot (0 = skip $ for them); for runs before books are fetched")
    ap.add_argument("--min-n", type=int, default=30)
    ap.add_argument("--top", type=int, default=25)
    ap.add_argument("--save-trades", default="")
    ap.add_argument("--venues", default="", help="keep only pairs whose legs are both on these venues (e.g. bybit,gate)")
    ap.add_argument("--side", default="both", choices=("both", "long-spot", "short-spot"),
                    help="long-spot = only trades that buy spot and short the perp (spot below its normal gap; no borrow)")
    ap.add_argument("--by-venue", action="store_true", help="report PS-same per venue (PS-same:bybit, ...) with its own grid, walk-forward and splits")
    a = ap.parse_args()
    a.kinds = set(a.kinds.split(","))
    a.venues = set(v for v in a.venues.split(",") if v)
    uni = json.load(open(os.path.join(a.dir, "universe.json")))
    a.borrow = {k: set(v) for k, v in (uni.get("borrow") or {}).items()}
    bks = book_stats(os.path.join(a.dir, "books.jsonl.gz"))
    days = (uni["t1"] - uni["t0"]) / 86400
    by_base = defaultdict(list)
    for m in uni["markets"]:
        p = os.path.join(a.dir, "bars", m["m"], m["s"].replace("/", "_") + ".json.gz")
        if not os.path.exists(p):
            continue
        m = dict(m, path=p, book=bks.get((m["m"], m["s"])))
        m["hs_tk"] = ((m["ask"] / m["bid"] - 1) / 2) if m.get("bid") and m.get("ask") else float("nan")
        by_base[m["base"]].append(m)
    jobs = [(b, ms) for b, ms in by_base.items() if len(ms) >= 2]
    print(f"basisrev study {time.strftime('%Y-%m-%d %H:%M', time.gmtime())} UTC | {len(jobs)} bases, "
          f"{sum(len(ms) for _, ms in jobs)} markets, window {days:.1f} d | books for {len(bks)} markets | "
          f"min bar ${a.min_bar_usd:.0f}, base {a.base_min} m, lag {a.lag} m, persist {a.persist}, fee x{a.fee_mult}, "
          f"borrow {a.borrow_pd}%/d, venues {','.join(sorted(a.venues)) or 'all'}{' (PS-same split by venue)' if a.by_venue else ''}{', side ' + a.side if a.side != 'both' else ''}, size cap: 4-side walk <= {a.slip_cap}% (max ${a.max_usd:,.0f})", flush=True)
    A = a
    acc, pst = {}, []
    for k, (ag, p) in enumerate(run_jobs(a, [(b, ms, None) for b, ms in jobs])):
        pst += p
        for key, arr in ag.items():
            acc.setdefault(key, Acc()).add(arr)
        if (k + 1) % 100 == 0:
            print(f"  pass 1: {k + 1}/{len(jobs)} bases", flush=True)
    picks = report_grid(a, acc, pst, days)
    if not picks:
        print("no cell with enough trades"); return
    rows = []
    for t, _ in run_jobs(a, [(b, ms, picks) for b, ms in jobs]):
        rows += t
    report_splits(a, rows, picks, days)
    if a.save_trades:
        with gzip.open(a.save_trades, "wt") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")
    print("\nDONE")


def run_jobs(a, jobs):
    if a.procs > 1:
        with Pool(a.procs, initializer=_init, initargs=(a,)) as pool:
            yield from pool.imap_unordered(do_base, jobs, chunksize=2)
    else:
        for job in jobs:
            yield do_base(job)


BINS = np.linspace(-50, 50, 20001)   # net % histogram for medians (0.005% bins)


class Acc:
    def __init__(self):
        self.n = 0
        self.s = np.zeros(5)
        self.win = 0
        self.hist = np.zeros(len(BINS) + 1, dtype=np.int64)
        self.hh = np.zeros(1500, dtype=np.int64)

    def add(self, arr):
        self.n += len(arr)
        self.s += arr.sum(axis=0)
        self.win += int((arr[:, 0] > 0).sum())
        self.hist += np.bincount(np.searchsorted(BINS, arr[:, 0] * 100), minlength=len(BINS) + 1)
        self.hh += np.bincount(np.minimum(arr[:, 4].astype(int), 1499), minlength=1500)

    @staticmethod
    def merge(xs):
        o = Acc()
        for x in xs:
            if x:
                o.n += x.n; o.s += x.s; o.win += x.win; o.hist += x.hist; o.hh += x.hh
        return o

    def med(self, h, edges):
        c = np.cumsum(h)
        i = int(np.searchsorted(c, c[-1] / 2))
        return float(edges[min(i, len(edges) - 1)])

    def summ(self, days):
        if not self.n:
            return None
        return {"n": self.n, "pd": self.n / days, "win": self.win / self.n * 100, "mean": self.s[0] / self.n * 100,
                "med": self.med(self.hist, BINS), "usd_d": self.s[3] / days, "hold": self.med(self.hh, np.arange(1500)),
                "gross": self.s[1] / self.n * 100, "fund": self.s[2] / self.n * 100}


def _init(a):
    global A
    A = a


def report_grid(a, acc, pst, days):
    print("\n== 1. GAP DISTRIBUTION (deviation from trailing level, per pair, then median across pairs) ==")
    for k in sorted({p["kind"] for p in pst}):
        ps = [p for p in pst if p["kind"] == k]
        hl = [p["hl"] for p in ps if p["hl"] is not None]
        print(f"{k:8s} pairs {len(ps):5d} | median |d| {np.median([p['med'] for p in ps]):.3f}% | p99 {np.median([p['p99'] for p in ps]):.3f}% | "
              f"minutes |d|>=0.5% {np.median([p['gt05'] for p in ps]) * 100:.2f}% >=1% {np.median([p['gt1'] for p in ps]) * 100:.2f}% | "
              f"half-life med {np.median(hl) if hl else float('nan'):.1f} m | cost (fee+spread) med "
              f"{np.median([p['fee'] + p['spread'] for p in ps]):.3f}% | size cap med ${np.median([p['cap'] for p in ps]):,.0f}, "
              f">= $1k {sum(p['cap'] >= 1000 for p in ps)} pairs")
    print("\n== 2. GRID (all pairs; X = entry |d|, H = max hold, ef = exit when |d| <= X*ef; $/d at the depth-capped size) ==")
    best = {}
    kinds = sorted({k[0] for k in acc})
    for k in kinds:
        print(f"\n-- {k} --")
        for ci, (X, H, EF) in enumerate(GRID):
            h1, h2 = acc.get((k, ci, 0)), acc.get((k, ci, 1))
            if not h1 and not h2:
                continue
            s = Acc.merge([h1, h2]).summ(days)
            s1 = h1.summ(days / 2) if h1 else None
            s2 = h2.summ(days / 2) if h2 else None
            print(f"X {X:4.2f}% H {H:5d} ef {EF:.1f} | {fmt(s)} | halves {s1['mean'] if s1 else float('nan'):+.3f}% / "
                  f"{s2['mean'] if s2 else float('nan'):+.3f}%")
            for hh, hs in ((0, s1), (1, s2)):
                if hs and hs["n"] >= a.min_n and (best.get((k, hh)) is None or hs["mean"] > best[(k, hh)][1]):
                    best[(k, hh)] = (ci, hs["mean"])
    print("\n== 3. WALK-FORWARD (cell picked on one half by mean, read on the other) ==")
    picks = {}
    for k in kinds:
        for tr, te in ((0, 1), (1, 0)):
            b = best.get((k, tr))
            if not b:
                continue
            ci = b[0]
            X, H, EF = GRID[ci]
            t = acc.get((k, ci, te))
            print(f"{k:8s} pick on half {tr + 1}: X {X}% H {H} ef {EF} (train mean {b[1]:+.3f}%) -> half {te + 1}: "
                  f"{fmt(t.summ(days / 2) if t else None)}")
            picks.setdefault(k, ci)
    return picks


def report_splits(a, trades, picks, days):
    bykc = defaultdict(list)
    for r in trades:
        bykc[(r[0], r[1])].append(r)
    print("\n== 4. SPLITS for each kind's half-1 pick (all trades of that cell) ==")
    for k, ci in picks.items():
        rows = bykc[(k, ci)]
        X, H, EF = GRID[ci]
        print(f"\n-- {k} X {X}% H {H} ef {EF} | peak capital in use ${concurrent_usd(rows):,.0f} --")
        for lab, fn in (("z<3", lambda r: r[8] < 3), ("z 3-6", lambda r: 3 <= r[8] < 6), ("z>=6", lambda r: r[8] >= 6),
                        ("funding agrees with gap", lambda r: r[9] == 1), ("funding against gap", lambda r: r[9] == 0),
                        ("no perp funding (A)", lambda r: r[9] == -1),
                        ("thin leg 24h vol <$1M", lambda r: r[10] < 1e6), ("thin leg $1-10M", lambda r: 1e6 <= r[10] < 1e7),
                        ("thin leg >=$10M", lambda r: r[10] >= 1e7), ("new listing in window", lambda r: r[11] == 1),
                        ("needs borrow, borrowable", lambda r: r[13] == 1), ("needs borrow, not borrowable/unknown", lambda r: r[13] == 2),
                        ("no short spot leg", lambda r: r[13] == 0), ("size cap >= $1k", lambda r: r[6] >= 1000),
                        ("size cap >= $10k", lambda r: r[6] >= 10000)):
            sub = [r for r in rows if fn(r)]
            h1 = summ([r for r in sub if r[2] == 0], days / 2)
            h2 = summ([r for r in sub if r[2] == 1], days / 2)
            print(f"  {lab:38s} {fmt(summ(sub, days))} | halves {h1['mean'] if h1 else float('nan'):+.3f} / {h2['mean'] if h2 else float('nan'):+.3f}")
        print("  top pairs by $ (both halves):")
        bp = defaultdict(list)
        for r in rows:
            bp[r[12]].append(r)
        top = sorted(bp.items(), key=lambda kv: -sum(r[3] * r[6] for r in kv[1]))[:a.top]
        for nm, rs in top:
            h1 = [r for r in rs if r[2] == 0]
            h2 = [r for r in rs if r[2] == 1]
            print(f"    {nm:42s} n {len(rs):4d} mean {np.mean([r[3] for r in rs]) * 100:+.3f}% cap ${rs[0][6]:>7,.0f} "
                  f"${sum(r[3] * r[6] for r in rs) / days:>8,.0f}/d | h1 ${sum(r[3] * r[6] for r in h1):,.0f} h2 ${sum(r[3] * r[6] for r in h2):,.0f}")


if __name__ == "__main__":
    main()
