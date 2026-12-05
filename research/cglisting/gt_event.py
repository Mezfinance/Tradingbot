"""GeckoTerminal-appearance study, step 2 (Mac, free, stdlib): does a hand-made pumpswap pool get a burst of
activity when it shows up in CoinGecko's on-chain API (GeckoTerminal new_pools), and does buying before that
moment and holding through it pay, with LP pulls counted as -100%?

Inputs: per-tx flows (flows-cache.jsonl and/or flows-cache-new.jsonl.gz from export_seen.py --flurry; rows
[t, slot, payer, d_tok, d_sol, tok_after, sol_after, ...], t = seconds after pool creation, d_sol > 0 = buy) and
gt_seen.json.gz from export_seen.py ({pool: [mint, dex, created_ts, seen_ts, pulled_ts, first]}).

A = seen_ts - created_ts = pool age when our 30 s poll first saw the pool on GeckoTerminal. The true appearance is
somewhere in the ~30 s before A (poll gap; more when GeckoTerminal rate-limited us), so the event is blurred by up
to ~30 s; the 'react' rows (entry after A) are what a bot polling GeckoTerminal like ours could actually do.
The flows cache only covers each pool's first ~180 s (window_s), so A must sit inside it to be used.

1. Appearance ages: all hand-made pools vs the ones with flows; created_ts vs the flows' create_ts sanity check.
2. Event-time activity in 10 s bins from A-60 to A+90: swaps/s, buy SOL/s as % of pool SOL, new payers/s, mean
   price change per bin. Each is also shown divided by the all-pool average at the SAME pool age (so a pool's
   natural decay with age doesn't look like an event effect): ratio > 1 after 0 and ~1 before = a GeckoTerminal
   spike.
3. Trades: entry at age A+L (L = -60,-30,-15,0 = before it is listed, which we can do because our on-chain feed
   sees the pool at second ~4; +15,+30 = react after the listing), exit at A+H (H = 15,30,60,90), price = last
   swap at or before the time; sized at 0.3% / 0.5% of pool SOL with constant-product impact both legs, minus
   --cost-pct (1%) round trip. Trap (-100%): pool SOL at or below 50% of its entry value at any row in the hold, or
   the scorer's pulled_ts inside the hold. An exit after the captured window is flat if the record is complete,
   otherwise censored (counted, shown as a worst case with censored = -100%).
   Control: the same entry/exit rule with each pool's A swapped for another pool's A (shuffled, 5 draws). An edge
   from the listing has to beat the control, not just be positive (young pools drift on their own).
   Halves by create_ts (early/late) for stability.

    python3 research/cglisting/gt_event.py --flows flows-cache.jsonl flows-cache-new.jsonl.gz --seen gt_seen.json.gz
"""
import argparse
import bisect
import gzip
import json
import random
from collections import defaultdict


def opener(p):
    return gzip.open(p, "rt") if p.endswith(".gz") else open(p)


def med(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else 0.0


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


def is_swap(t):
    return (len(t) > 6 and t[0] is not None and t[3] is not None and t[4] is not None and t[3] != 0
            and (t[3] < 0) == (t[4] > 0) and t[5] and t[6])


class Pool:
    """One pool's first ~180 s in seconds after creation."""

    def __init__(self, pid, rec, ct):
        txs = rec.get("txs") or []
        self.pid, self.ct = pid, ct
        self.complete = bool(rec.get("complete"))
        self.window = float(rec.get("window_s") or 180)
        sw = sorted((float(t[0]), t) for t in txs if is_swap(t))
        self.t = [x[0] for x in sw]
        self.sol = [x[1][6] for x in sw]
        self.px = [x[1][6] / x[1][5] for x in sw]
        self.dsol = [x[1][4] for x in sw]
        self.payer = [x[1][2] for x in sw]
        # every successful row with reserves (swaps AND LP adds/withdrawals): an LP pull shows in sol_after
        ok = [t for t in txs if len(t) > 6 and t[0] is not None and t[6] is not None
              and not (len(t) > 8 and t[8] is True) and not (t[5] == 0 and t[6] == 0)]
        rows = sorted((float(t[0]), t[6]) for t in ok)
        self.rt = [r[0] for r in rows]
        self.rsol = [r[1] for r in rows]
        self.pull_rel = None
        seen, self.new = set(), []
        for p in self.payer:
            self.new.append(p not in seen)
            seen.add(p)

    def at(self, x):
        i = bisect.bisect_right(self.t, x) - 1
        return (self.px[i], self.sol[i]) if i >= 0 else None

    def leg(self, t_in, t_out, min_sol):
        """('ok', gross, sol_in, sol_out) | 'trap' | 'cens' | None (no price / too small)."""
        a = self.at(t_in)
        if a is None or a[1] < min_sol:
            return None
        if self.pull_rel is not None and t_in < self.pull_rel <= t_out:
            return "trap"
        floor = 0.5 * a[1]
        j = bisect.bisect_right(self.rt, t_in)
        k = bisect.bisect_right(self.rt, t_out)
        if any(s <= floor for s in self.rsol[j:k]):
            return "trap"
        last = self.rt[-1] if self.rt else 0
        if t_out > last and not (self.complete and t_out <= self.window - 2):
            return "cens"
        b = self.at(t_out)
        return ("ok", b[0] / a[0], a[1], b[1])


def sized(leg, frac, cost):
    if leg == "trap":
        return -1.0
    _, g, se, sx = leg
    if not frac:
        return g - 1 - cost
    return max(-1.0, min(g / ((1 + frac) * (1 + frac * se * g / sx)) - 1.0 - cost, 10.0))


def stat(xs):
    if not xs:
        return "n     0"
    return (f"n {len(xs):5d}  mean {100*sum(xs)/len(xs):+6.2f}%  med {100*med(xs):+6.2f}%  "
            f"win {100*sum(x > 0 for x in xs)/len(xs):3.0f}%")


def load_flows(paths):
    out = {}
    for p in paths:
        n = new = 0
        with opener(p) as fh:
            for line in fh:
                if not line.strip():
                    continue
                r = json.loads(line)
                rec = r.get("rec") or r
                pool = r.get("pool")
                if not pool or str(r.get("token_mint") or "").endswith("pump") or not rec.get("txs"):
                    continue
                n += 1
                if pool in out:
                    continue
                P = Pool(pool, rec, float(rec.get("create_ts") or r.get("create_ts") or 0))
                if len(P.t) >= 3:
                    out[pool] = P
                    new += 1
        print(f"flows {p}: {n} pools, {new} new with >= 3 swaps")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--seen", required=True)
    ap.add_argument("--cost-pct", type=float, default=1.0)
    ap.add_argument("--min-sol", type=float, default=20.0)
    ap.add_argument("--fracs", default="0,0.003,0.005")
    ap.add_argument("--entries", default="-60,-30,-15,0,15,30")
    ap.add_argument("--exits", default="15,30,60,90")
    a = ap.parse_args(argv)
    cost = a.cost_pct / 100
    fracs = [float(x) for x in a.fracs.split(",")]
    entries = [float(x) for x in a.entries.split(",")]
    exits = [float(x) for x in a.exits.split(",")]

    with opener(a.seen) as fh:
        seen = json.load(fh)
    pools = load_flows(a.flows)

    # ---- 1. appearance ages
    lag_all = [v[3] - v[2] for v in seen.values()]
    print(f"\n=== 1. pool age when first seen on GeckoTerminal (our 30 s poll), hand-made pumpswap ===")
    print(f"all pools in gt_seen: n {len(lag_all)}  p10 {pct(lag_all,.1):.0f}  p25 {pct(lag_all,.25):.0f}  "
          f"med {pct(lag_all,.5):.0f}  p75 {pct(lag_all,.75):.0f}  p90 {pct(lag_all,.9):.0f} s")
    both = [p for p in pools if p in seen]
    print(f"pools with flows: {len(pools)}, of which in gt_seen: {len(both)}")
    dct = [pools[p].ct - seen[p][2] for p in both if pools[p].ct > 1e9]
    if dct:
        print(f"flows create_ts - GeckoTerminal created_ts: med {med(dct):+.1f} s, p10 {pct(dct,.1):+.1f}, "
              f"p90 {pct(dct,.9):+.1f}  (A is measured from the flows create_ts, so t=0 matches the per-tx clock)")
    A, used = {}, []
    for p in both:
        P = pools[p]
        base = P.ct if P.ct > 1e9 else seen[p][2]
        A[p] = seen[p][3] - base
        pr = seen[p][4]
        if pr:
            P.pull_rel = pr - base
    inwin = [p for p in both if 0 < A[p] < pools[p].window - 15]
    la = [A[p] for p in both]
    print(f"A over flows pools: med {med(la):.0f} s, p25 {pct(la,.25):.0f}, p75 {pct(la,.75):.0f}; "
          f"inside the captured window (0 < A < window-15): {len(inwin)}")
    print(f"scorer pulled_ts known for {sum(1 for p in both if seen[p][4] is not None)} of {len(both)} "
          f"(pulled: {sum(1 for p in both if seen[p][4])})")
    if not inwin:
        print("no pools with the appearance inside the flows window; nothing more to measure")
        return 0

    # ---- 2. event-time activity
    BIN = 10
    agebins = defaultdict(lambda: [0.0, 0.0, 0.0, 0])  # age bin -> swaps, buy SOL rel, new payers, pool-count
    for P in pools.values():
        w = int(P.window // BIN)
        for b in range(w):
            agebins[b][3] += 1
        for i, x in enumerate(P.t):
            b = int(x // BIN)
            if b < w:
                agebins[b][0] += 1
                if P.dsol[i] > 0 and P.sol[i] > 0:
                    agebins[b][1] += P.dsol[i] / P.sol[i]
                agebins[b][2] += P.new[i]
    base = {b: [v[0] / v[3], v[1] / v[3], v[2] / v[3]] for b, v in agebins.items() if v[3]}
    rel = defaultdict(lambda: [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, []])
    for p in inwin:
        P = pools[p]
        w = int(P.window // BIN)
        cnt = defaultdict(lambda: [0, 0.0, 0])
        for i, x in enumerate(P.t):
            b = int(x // BIN)
            if b < w:
                c = cnt[b]
                c[0] += 1
                if P.dsol[i] > 0 and P.sol[i] > 0:
                    c[1] += P.dsol[i] / P.sol[i]
                c[2] += P.new[i]
        for r in range(-6, 9):
            t0 = A[p] + r * BIN
            b = int(t0 // BIN)
            if t0 < 0 or b >= w or b not in base:
                continue
            c = cnt.get(b, [0, 0.0, 0])
            e = base[b]
            R = rel[r]
            R[0] += c[0]
            R[1] += c[1]
            R[2] += c[2]
            R[3] += e[0]
            R[4] += e[1]
            R[5] += e[2]
            R[6] += 1
            p0, p1 = P.at(t0), P.at(t0 + BIN)
            if p0 and p1:
                R[7].append(p1[0] / p0[0] - 1)
    print(f"\n=== 2. activity around the GeckoTerminal appearance (10 s bins; ratio = vs all pools at the same age) ===")
    print("  bin(s)     pools  swaps/s  ratio   buySOL%/s ratio   new/s  ratio   px chg med  mean")
    for r in range(-6, 9):
        R = rel.get(r)
        if not R or not R[6]:
            continue
        n = R[6]
        f = lambda i, j: (R[i] / R[j]) if R[j] else float("nan")
        print(f"  {r*BIN:+4d}..{(r+1)*BIN:+4d} {n:6d}  {R[0]/n/BIN:7.2f} {f(0,3):6.2f}   "
              f"{100*R[1]/n/BIN:8.3f} {f(1,4):6.2f}   {R[2]/n/BIN:5.2f} {f(2,5):6.2f}   "
              f"{100*med(R[7]):+6.2f}% {100*sum(R[7])/max(1,len(R[7])):+6.2f}%")

    # ---- 3. trades
    def trade_set(Amap, plist):
        res = defaultdict(list)          # (L, H) -> [leg]
        cens = defaultdict(int)
        for p in plist:
            P = pools[p]
            for L in entries:
                for H in exits:
                    if H <= L:
                        continue
                    ti, to = Amap[p] + L, Amap[p] + H
                    if ti < 4:           # our on-chain feed decides at second ~4
                        continue
                    lg = P.leg(ti, to, a.min_sol)
                    if lg is None:
                        continue
                    if lg == "cens":
                        cens[(L, H)] += 1
                        continue
                    res[(L, H)].append((lg, p))
        return res, cens

    order = sorted(inwin, key=lambda p: pools[p].ct)
    early = set(order[:len(order) // 2])
    real, cens = trade_set(A, inwin)
    rng = random.Random(7)
    ctrl = defaultdict(list)
    for _ in range(5):
        vals = [A[p] for p in inwin]
        rng.shuffle(vals)
        sh = dict(zip(inwin, vals))
        cr, _ = trade_set(sh, inwin)
        for k, v in cr.items():
            ctrl[k] += v
    print(f"\n=== 3. enter at A+L, exit at A+H (s), min {a.min_sol:.0f} SOL, cost {a.cost_pct:.1f}% RT, traps -100% ===")
    print("    control = same rule with A taken from another pool (5 shuffles): the listing effect is real - ctrl")
    for fr in fracs:
        lab = "mid" if not fr else f"{100*fr:.1f}% of pool"
        print(f"\n-- size {lab}")
        for L in entries:
            for H in exits:
                if (L, H) not in real:
                    continue
                legs = real[(L, H)]
                xs = [sized(lg, fr, cost) for lg, _ in legs]
                cx = [sized(lg, fr, cost) for lg, _ in ctrl[(L, H)]]
                tr = sum(1 for lg, _ in legs if lg == "trap")
                e = [sized(lg, fr, cost) for lg, p in legs if p in early]
                l_ = [sized(lg, fr, cost) for lg, p in legs if p not in early]
                c = cens.get((L, H), 0)
                worst = (sum(xs) - c) / max(1, len(xs) + c)
                tag = "before" if L < 0 else ("at" if L == 0 else "react")
                print(f"  L{L:+4.0f} H{H:+4.0f} {tag:6s} {stat(xs)}  traps {tr:3d}  cens {c:3d} (worst mean "
                      f"{100*worst:+.2f}%)  | ctrl mean {100*sum(cx)/max(1,len(cx)):+6.2f}% med {100*med(cx):+6.2f}%"
                      f"  | halves {100*sum(e)/max(1,len(e)):+.2f} / {100*sum(l_)/max(1,len(l_)):+.2f}")
    print("\nRead: a listing spike shows as ratio > 1 in the bins after 0 in part 2, and as 'before' rows that beat"
          " their control on mean (traps included) in both halves in part 3.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
