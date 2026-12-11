"""Buy right after a wash-bot SELL leg (12-10, Jerome: "let's look at buying after a washbot sell leg").

Idea: wash bots in hand-made pumpswap pools alternate buy and sell legs. If a sell leg is usually followed by a buy
leg within a few seconds, buying at N+1 right after the sell and holding 2-4 s (5-10 slots) could catch the bounce.
The 12-04 wash_rhythm study tried 'ctrl sell' / 'alt4' at holds 2-3 only (median -1.0: the next leg was too small for
the cost). This study tests the longer 5-10 slot hold, with the live costs, split by sell-leg size and busyness.

Read only, no API. Runs on the Mac on the flows files (flows-hist.jsonl = 8-week Helius history of hand-made pools,
flows-cache.jsonl, capture merges). Same loader, dedup, trim, pull guard and artifact drop as absmove_lead /
wash_rhythm.

Trigger at slot N (causal: only data through the end of N):
  any leg       every price-changing slot (control: "buy at any time")
  any sell      every slot whose net price move is down
  wash pair     a sell slot whose SOL change undoes the previous leg (an up leg) within 15%: a buy-then-sell round trip
  alt4 sell     the last 4 legs alternate up/down, the last one down (a wash rhythm, next leg predicted up)
  wallet sell   (per-swap recs only: flows-hist / flows-cache) a sell at N by a wallet that already both bought and
                sold in this pool before N (a round-tripping bot) -- the closest thing to a known wash wallet
Each is split by the sell leg's size (|net price move at N|: <0.5%, 0.5-1, 1-2, 2-5, 5-10, 10-20, 20%+) and by pool
busyness (active slots in the 10 before N: quiet 0-2, mid 3-5, busy 6-10).

Trade: enter at the front of N+1 (end-of-N price; live fills land at N+1), sell at the end of N+h, h in --holds
(default 5,6,8,10 slots ~ 2-4 s). One position per pool per cell (a fire inside an open trade is skipped). Costs:
--cost-pct round trip (default 1%, the house fee convention) + constant-product impact on both legs at a buy of
0.2/0.5/1/2% of the pool's SOL + a fixed SOL cost per round trip for each send path in --send-costs (12-10,
Jerome: no Jito, Helius send and the fast Helius Sender only):
  helius_send   0.0005 SOL = 2 txs x (5,000 lamport base fee + ~0.0002 SOL priority fee: PRIORITY_MICRO 1e6 x ~200k
                CU), staked Helius sendTransaction, no tip
  sender_swqos  0.0005 SOL = the same + 2 x 0.000005 SOL tip, Helius Sender ?swqos_only=true (no Jito; Sender Max,
                min tip 0.001 SOL, also routes via Jito, so it is left out)
  stress        0.0025 SOL (the earlier washhist direct-send figure) as a stress row
Both send paths are assumed to land at N+1 (Jerome: live fills land at N+1). Rugs = -100%:
an LP pull in the hold, SOL <= 50% of SOL at N in the hold (flurry_study pull guard), or the scorer's pulled_ts
(--pulled json, mapped at 0.4 s/slot, 3-slot slack). Pools under --min-sol-res SOL at N are skipped; trades whose exit
is past the end of the record are dropped unless they were rugged.

Robustness per cell and size: time halves (pools split at the median create_ts), leave-one-pool-out (the worst mean
SOL/trade after dropping any single pool, i.e. without the best pool), per file. PASS = n >= --min-n, pools >=
--min-pools, and mean SOL/trade > 0 in full, in both halves and leave-one-pool-out. $/day = mean SOL/trade x fires per
pool x --pools-day (958 hand-made pools/day, 30-day watch.db count) x --sol-usd.

Caveats: mid prices on untouched pools (CLAUDE.md conventions: a hypothesis only, never a sizing call); flows-hist
pools come from watch.db, which keeps GeckoTerminal-listed pools (survivor bias, it inflates results); fires per pool
times 958 assumes the sample pools are typical.

    python research/tenx/sellbuy.py --flows flows-hist.jsonl flows-cache.jsonl --pulled pulled_all.json > sellbuy.out
"""
from __future__ import annotations

import argparse
import bisect
import heapq
import json
import os
import statistics
import sys
import time
from array import array
from collections import defaultdict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from tradingbot import absmove_lead as al  # noqa: E402
from tradingbot import flurry_study as fl  # noqa: E402
from tradingbot import wash_rhythm as wr  # noqa: E402

KINDS = ("any leg", "any sell", "wash pair", "alt4 sell", "wallet sell")
BANDS = ((0.0, 0.005), (0.005, 0.01), (0.01, 0.02), (0.02, 0.05), (0.05, 0.10), (0.10, 0.20), (0.20, 1.01))
BUSY = (("quiet", 0, 2), ("mid", 3, 5), ("busy", 6, 10))
PAIR_TOL = 0.15
SLOT_S = 0.4


def band_of(x):
    for lo, hi in BANDS:
        if lo <= x < hi:
            return (lo, hi)
    return None


def band_lab(b):
    lo, hi = b
    return f"{lo * 100:g}-{hi * 100:g}%" if hi <= 1.0 else f"{lo * 100:g}%+"


def busy_of(a):
    return next(lab for lab, lo, hi in BUSY if lo <= a <= hi)


def pool_events(ser, flow, rec):
    """[(N, kind, |move at N|, act10)] for one pool, causal."""
    act_slots = [x["slot"] for x in flow["slots"] if x["n_buys"] or x["n_sells"]]

    def act10(n):
        return bisect.bisect_left(act_slots, n) - bisect.bisect_left(act_slots, n - 10)

    # wallets that both bought and sold before slot N; sells per slot by wallet
    legs = wr.swap_legs(rec)
    sells_at = defaultdict(set)
    for slot, payer, sg, _sz in legs:
        if sg < 0:
            sells_at[slot].add(payer)
    first_buy, first_sell = {}, {}
    for slot, payer, sg, _sz in legs:
        d = first_buy if sg > 0 else first_sell
        if payer not in d or slot < d[payer]:
            d[payer] = slot

    out = []
    L = ser.legs
    for j, (slot, sign, rel, ds) in enumerate(L):
        a = act10(slot)
        out.append((slot, "any leg", rel, a))
        if sign > 0:
            continue
        out.append((slot, "any sell", rel, a))
        if j >= 1 and L[j - 1][1] > 0 and ds is not None and L[j - 1][3] is not None and L[j - 1][3] > 0:
            if abs(abs(ds) / L[j - 1][3] - 1.0) <= PAIR_TOL:
                out.append((slot, "wash pair", rel, a))
        if j >= 3:
            sg = [L[x][1] for x in range(j - 3, j + 1)]
            if all(p != q for p, q in zip(sg, sg[1:])):
                out.append((slot, "alt4 sell", rel, a))
        if any(first_buy.get(w, 1 << 62) < slot and first_sell.get(w, 1 << 62) < slot for w in sells_at.get(slot, ())):
            out.append((slot, "wallet sell", rel, a))
    return out


def trade(ser, n, h, cost, est_pull):
    """(ret, leg) like Series.trade plus the scorer pulled_ts and the end-of-record rule; None if untradable."""
    if est_pull is not None and n < est_pull + 3 and est_pull - 3 <= n + h:
        s0 = ser.sol_at(n)
        if s0 is None or s0 < fl.MIN_SOL_RES:
            return None
        return (-1.0, None)
    t = ser.trade(n, h, cost)
    if t is None:
        return None
    if n + h > ser.s[-1] and t[0] > -0.999:
        return None                                   # exit past the data: unknown, dropped (rugs kept)
    return t


def sized_sol(ret, leg, sol, cost, fr, fixed_sol):
    """SOL P&L of one trade at fr of the pool's SOL at N (impact both legs, cost, fixed SOL)."""
    stake = fr * sol
    if ret <= -0.999:
        r = -1.0
    elif leg is not None:
        r = al.sized_frac([(None, None, ret, leg)], cost, fr)[0]
    else:
        return None
    return stake * r - fixed_sol


def parse_sizes(txt):
    """--fracs entries (12-11, Jerome: is % of pool the best size metric?): '0.01' = 1% of the pool's SOL at N;
    'out0.10c0.01' = 10% of the SOL that left the pool in the dip at N (SOL at the previous slot end minus SOL at N),
    capped at 1% of the pool's SOL. Returns [(label, kind, x, cap)]."""
    out = []
    for t in txt.split(","):
        t = t.strip()
        if t.startswith("out"):
            k, c = t[3:].split("c")
            out.append((f"{float(k) * 100:g}%out<={float(c) * 100:g}%", "out", float(k), float(c)))
        else:
            out.append((f"{float(t) * 100:g}%", "pool", float(t), None))
    return out


def size_frac(spec, ser, n, sol):
    """Buy size as a fraction of the pool's SOL at N for one size spec (None = no trade at this size)."""
    _, kind, x, cap = spec
    if kind == "pool":
        return x
    i = ser._i(n)
    prev = ser.sol[i - 1] if i >= 1 else None
    if prev is None or not sol or prev <= sol:
        return None
    return min(x * (prev - sol) / sol, cap)


TOPK = 20                                               # pools kept per cell for the leave-one-pool-out check


class Acc:
    """Running totals for one cell (kind, band, busy, hold): rets for the mid stats, and per (size, send path) the
    SOL P&L sums overall / per time half / per file plus the TOPK pools by summed SOL (leave-one-pool-out)."""

    __slots__ = ("rets", "traps", "nxt", "pools", "by", "stake")

    def __init__(self):
        self.rets = array("d")
        self.traps = 0
        self.nxt = [0, 0, 0]
        self.pools = 0
        self.by = {}                                     # (fi, ci) -> [sum, n, sumA, nA, sumB, nB, {file: [s, n]}, heap]
        self.stake = {}                                  # fi -> [sum of stake SOL, n]


def collect(comb, holds, cost, pulled, fracs, costs):
    """{(kind, band, busy, h): Acc}, pools with a usable flow, pools per file, the time-split create_ts."""
    ts_all = [m.get("create_ts") or 0.0 for m in comb.metas if m.get("create_ts")]
    t_mid = statistics.median(ts_all) if ts_all else 0.0
    accs = defaultdict(Acc)
    n_pools = 0
    per_file_pools = defaultdict(int)
    for i, m in enumerate(comb.metas):
        rec = comb.get(m["pool"])
        flow = fl.slot_flow(rec) if rec else None
        if not flow:
            continue
        n_pools += 1
        f = comb.file_of.get(m["pool"])
        per_file_pools[f] += 1
        ts = m.get("create_ts") or 0.0
        half = None if not ts else (0 if ts < t_mid else 1)
        ser = wr.Series(flow)
        est = None
        pt = pulled.get(m["pool"])
        if pt and ts:
            e = ser.s[0] + int((float(pt) - float(ts)) / SLOT_S)
            est = e if e >= ser.s[0] else None
        evs = sorted(pool_events(ser, flow, rec))
        local = defaultdict(lambda: defaultdict(lambda: [0.0, 0]))   # cell -> (fi, ci) -> [sum, n] for this pool
        for h in holds:
            busy_until = {}                             # cell -> exit slot of the open trade (one position per cell)
            cache = {}
            for n, kind, rel, a in evs:
                b = band_of(rel)
                if b is None:
                    continue
                bz = busy_of(min(a, 10))
                for k in ((kind, b, bz), (kind, b, "all"), (kind, "all", bz), (kind, "all", "all")):
                    if n < busy_until.get(k, -1):        # still holding (exit at the end of n0 + h)
                        continue
                    if n not in cache:
                        t = trade(ser, n, h, cost, est)
                        if t is None:
                            cache[n] = None
                        else:
                            sol = ser.sol_at(n)
                            frs = [size_frac(sp, ser, n, sol) if sol else None for sp in fracs]
                            q = [[sized_sol(t[0], t[1], sol, cost, fr, c) if fr else None for _, c in costs]
                                 for fr in frs]
                            stakes = [fr * sol if fr else None for fr in frs]
                            cache[n] = (t[0], wr.next_leg_sign(ser, n, h), q, stakes)
                    if cache[n] is None:
                        break
                    ret, nxt, q, stakes = cache[n]
                    busy_until[k] = n + h
                    cell = k + (h,)
                    acc = accs[cell]
                    acc.rets.append(ret)
                    acc.traps += ret <= -0.999
                    acc.nxt[0 if nxt > 0 else (1 if nxt < 0 else 2)] += 1
                    for fi, st in enumerate(stakes):
                        if st:
                            z = acc.stake.setdefault(fi, [0.0, 0])
                            z[0] += st
                            z[1] += 1
                    loc = local[cell]
                    for fi, row in enumerate(q):
                        for ci, v in enumerate(row):
                            if v is None:
                                continue
                            s = loc[(fi, ci)]
                            s[0] += v
                            s[1] += 1
        for cell, loc in local.items():
            acc = accs[cell]
            acc.pools += 1
            for key, (s, k) in loc.items():
                b = acc.by.get(key)
                if b is None:
                    b = acc.by[key] = [0.0, 0, 0.0, 0, 0.0, 0, {}, []]
                b[0] += s
                b[1] += k
                if half is not None:
                    b[2 + 2 * half] += s
                    b[3 + 2 * half] += k
                fs = b[6].setdefault(f, [0.0, 0])
                fs[0] += s
                fs[1] += k
                item = (s, k, i)
                if len(b[7]) < TOPK:
                    heapq.heappush(b[7], item)
                elif item > b[7][0]:
                    heapq.heapreplace(b[7], item)
        if (i + 1) % 500 == 0:
            print(f"  ... {i + 1}/{len(comb.metas)} pools read", file=sys.stderr, flush=True)
    return accs, n_pools, per_file_pools, t_mid


def stats(b):
    """mean SOL/trade full, halves, and the worst mean after dropping one of the TOPK best pools."""
    if b is None or not b[1]:
        return None
    tot, n = b[0], b[1]
    lopo = min(((tot - s) / (n - k) for s, k, _ in b[7] if n - k > 0), default=float("nan"))
    return {"n": n, "mean": tot / n, "A": b[2] / b[3] if b[3] else float("nan"),
            "B": b[4] / b[5] if b[5] else float("nan"), "nA": b[3], "nB": b[5], "lopo": lopo, "files": b[6]}


def med(xs):
    return statistics.median(xs) * 100 if xs else float("nan")


def report(accs, n_pools, per_file, t_mid, holds, fracs, cost, costs, pools_day, sol_usd, min_n, min_pools, files):
    fixed_sol = costs[0][1]
    out = [f"pools with a usable flow: {n_pools}  (" + ", ".join(
        f"{os.path.basename(f)} {per_file.get(f, 0)}" for f in files) + ")",
        f"time halves split at {time.strftime('%Y-%m-%d %H:%M', time.gmtime(t_mid))} UTC (pool create_ts median)",
        f"costs: {cost * 100:g}% round trip + impact both legs + a fixed SOL per round trip by send path: "
        + ", ".join(f"{k} {v:g}" for k, v in costs) + f"; $/day = SOL/trade x fires per pool x {pools_day:g} "
        f"pools/day x ${sol_usd:g}/SOL", f"PART 1 is at {costs[0][0]} ({fixed_sol:g} SOL); PART 2 lists each path", ""]
    out.append("PART 1  every cell (kind x sell-leg size x busyness), mid-to-mid and SOL/trade at each size")
    out.append(f"  cols: n, pools, mid median %, mid mean %, win %, traps, next leg up/down/none %, then per size: "
               f"mean SOL/trade [A half / B half / worst after dropping one of the {TOPK} best pools]")
    passes = []
    band_keys = ["all"] + list(BANDS)
    for kind in KINDS:
        for h in holds:
            out.append("")
            out.append(f"== {kind}  hold {h} ==")
            for b in band_keys:
                for bz in ("all",) + tuple(x[0] for x in BUSY):
                    acc = accs.get((kind, b, bz, h))
                    if acc is None or not acc.rets:
                        continue
                    rs = acc.rets
                    nn = len(rs)
                    line = (f"  {('all sizes' if b == 'all' else band_lab(b)):>9} {bz:>5}  n {nn:6d}  pools "
                            f"{acc.pools:5d}  med {med(rs):+6.2f}  mean {statistics.fmean(rs) * 100:+6.2f}  win "
                            f"{100 * sum(r > 0 for r in rs) / nn:3.0f}  traps {acc.traps:4d}  next "
                            f"{100 * acc.nxt[0] / nn:.0f}/{100 * acc.nxt[1] / nn:.0f}/{100 * acc.nxt[2] / nn:.0f}")
                    for fi, fr in enumerate(fracs):
                        for ci, (cname, csol) in enumerate(costs):
                            s = stats(acc.by.get((fi, ci)))
                            if s is None:
                                continue
                            if ci == 0:
                                z = acc.stake.get(fi)
                                line += (f"  | {fr[0]}"
                                         + (f" (~{z[0] / z[1]:.2f} SOL)" if z and z[1] else "")
                                         + f": {s['mean']:+.4f} [{s['A']:+.4f}/{s['B']:+.4f}/{s['lopo']:+.4f}]")
                            if (s["n"] >= min_n and acc.pools >= min_pools and s["mean"] > 0 and s["A"] > 0
                                    and s["B"] > 0 and s["lopo"] > 0):
                                passes.append((cname, kind, b, bz, h, fr, s, acc.pools))
                    out.append(line)
    out.append("")
    out.append(f"PART 2  PASS cells (n >= {min_n}, pools >= {min_pools}, mean SOL/trade > 0 in full, both halves and "
               f"without any one of the {TOPK} best pools), best first by $/day")
    for cname, csol in costs:
        out.append("")
        out.append(f"== send path {cname} ({csol:g} SOL per round trip) ==")
        ranked = []
        for cn, kind, b, bz, h, fr, s, pools in passes:
            if cn != cname:
                continue
            per_pool = s["n"] / max(n_pools, 1)
            ranked.append((s["mean"] * per_pool * pools_day * sol_usd, kind, b, bz, h, fr, s, pools, per_pool))
        if not ranked:
            out.append("  none")
        ranked.sort(key=lambda x: -x[0])
        for usd, kind, b, bz, h, fr, s, pools, per_pool in ranked[:30]:
            out.append(f"  ${usd:8.2f}/day  {kind:11} {('all sizes' if b == 'all' else band_lab(b)):>9} {bz:>5} "
                       f"hold {h:2d} size {fr[0]}  n {s['n']} pools {pools}  SOL/trade {s['mean']:+.4f}  "
                       f"A {s['A']:+.4f} (n{s['nA']}) B {s['B']:+.4f} (n{s['nB']})  LOPO {s['lopo']:+.4f}  "
                       f"fires/pool {per_pool:.3f} -> {per_pool * pools_day:.0f}/day market")
            out.append("      by file: " + "  ".join(
                f"{os.path.basename(f)} n{s['files'][f][1]} {s['files'][f][0] / s['files'][f][1]:+.4f}"
                for f in files if f in s["files"] and s["files"][f][1]))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--flows", nargs="+", required=True, help="flows files (first file wins on a shared pool)")
    ap.add_argument("--pulled", help="json {pool: pulled_ts or 0} (scorer pulls, step 17a/19a)")
    ap.add_argument("--holds", default="2,3,4", help="hold slots (Jerome 12-10: max 2-4 slots, hold 10 never)")
    ap.add_argument("--fracs", default="0.002,0.005,0.01,0.02", help="sizes: 0.01 = 1%% of the pool's SOL at N; out0.10c0.01 = 10%% of the SOL the dip took out of the "
                         "pool at N, capped at 1%% of pool SOL")
    ap.add_argument("--min-sol-res", type=float, default=20.0)
    ap.add_argument("--cost-pct", type=float, default=fl.DEFAULT_COST_PCT)
    ap.add_argument("--send-costs", default="helius_send=0.0005,sender_swqos=0.0005,stress=0.0025",
                    help="name=SOL per round trip, first one used in PART 1 (no Jito paths)")
    ap.add_argument("--pools-day", type=float, default=958.0)
    ap.add_argument("--sol-usd", type=float, default=57.0)
    ap.add_argument("--min-n", type=int, default=30)
    ap.add_argument("--min-pools", type=int, default=10)
    a = ap.parse_args(argv)
    holds = [int(x) for x in a.holds.split(",")]
    fracs = parse_sizes(a.fracs)
    pulled = json.load(open(a.pulled)) if a.pulled else {}
    costs = [(k, float(v)) for k, v in (x.split("=") for x in a.send_costs.split(","))]
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, a.min_sol_res
        comb = al.Combined(a.flows)
        files = [p for p, _, _ in comb.per_file]
        head = [f"flows {p}: {n} pools, {k} new" for p, n, k in comb.per_file]
        head.append(f"pools {len(comb.metas)}  guard ON (min SOL {a.min_sol_res:g})  pulled_ts "
                    f"{sum(1 for v in pulled.values() if v)}  |  mid prices on untouched pools: hypothesis only")
        accs, n_pools, per_file, t_mid = collect(comb, holds, a.cost_pct / 100.0, pulled, fracs, costs)
        body = report(accs, n_pools, per_file, t_mid, holds, fracs, a.cost_pct / 100.0, costs, a.pools_day,
                      a.sol_usd, a.min_n, a.min_pools, files)
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    text = "\n".join(head + [""] + body)
    print(text, flush=True)
    return text


if __name__ == "__main__":
    main()
