"""Lead check for the big abs-move momentum band (12-03, Jerome). Read only, no Helius.

The 12-03 guarded `flurry-study --scalp` on ourflows-ABC-cov.jsonl showed the abs-move bands of 20%+ paying on mean
AND median (20-30%: +3..5% mean, +2..3% median at holds 3-6; 30%+: +2%/+2% at holds 5-6) on only ~76 trades.
This answers, for the same trades (same guard, same artifact drop, same cost):
  1. Breadth: how many distinct pools / tokens carry them, the top pools' share of the summed return, the mean
     with the top 1 and top 3 pools left out, and the pool-weighted mean (each pool's mean counted once).
  2. Direction: the abs band mixes up-spikes and down-spikes; each row is split up / down.
  3. Feed lag: entry at the front of N+1 (study), N+2 and N+3, with the guard window anchored at the decision N.
Mid-to-mid on untouched pools, so a hypothesis only (see CLAUDE.md conventions).

python -m tradingbot.absmove_lead --flows ourflows-ABC-cov.jsonl [--bands 0.2,0.3] [--offsets 1,2,3]
    [--holds 1-6] [--min-sol-res 20] [--cost-pct 1.0]
"""
from __future__ import annotations

import argparse
import statistics
from collections import defaultdict

from . import flurry_study as fl


def collect(have, metas, bands, offsets, holds, cost):
    """trades[(band, dir, off, hold)] = list of (pool, mint, ret). A trade is a slot whose |move| sits in the band."""
    tgt = fl._tgt()
    trades = defaultdict(list)
    fires = defaultdict(set)                              # (band, dir) -> {(pool, slot)}
    for m in metas:
        rec = have.get(m["pool"])
        flow = fl.slot_flow(rec) if rec else None
        if not flow:
            continue
        bank = fl._slot_bank(flow, m.get("create_ts") or 0.0, tgt)
        slots, pull = flow["slots"], flow["pull_slot"]
        for i, b in enumerate(bank):
            am = b["f"]["abs_move"]
            band = next((bd for bd in bands if bd[0] <= am < bd[1]), None)
            if band is None:
                continue
            d = "up" if b["f"].get("move", 0.0) > 0 else "down"
            fires[(band, d)].add((m["pool"], slots[i]["slot"]))
            for off in offsets:
                for h in holds:
                    r = fl._scalp(slots, pull, i, h, cost, entry_offset=off)
                    if r is not None:
                        trades[(band, d, off, h)].append((m["pool"], m.get("token_mint"), r))
    return trades, fires


def breadth(rows):
    """Concentration of a cell's trades across pools."""
    if not rows:
        return {"n": 0}
    rets = [r for _, _, r in rows]
    by_pool = defaultdict(list)
    for p, _, r in rows:
        by_pool[p].append(r)
    sums = sorted(((sum(v), p) for p, v in by_pool.items()), reverse=True)
    pos = sum(s for s, _ in sums if s > 0)

    def _drop(k):
        keep = {p for _, p in sums[k:]}
        rr = [r for p, _, r in rows if p in keep]
        return statistics.fmean(rr) if rr else None

    return {"n": len(rets), "pools": len(by_pool), "tokens": len({t for _, t, _ in rows}),
            "mean": statistics.fmean(rets), "median": statistics.median(rets),
            "win": 100.0 * sum(1 for r in rets if r > 0) / len(rets),
            "rug": 100.0 * sum(1 for r in rets if r <= -0.999) / len(rets),
            "pool_mean": statistics.fmean(statistics.fmean(v) for v in by_pool.values()),
            "top1_share": 100.0 * max(sums[0][0], 0) / pos if pos > 0 else 0.0,
            "top3_share": 100.0 * sum(max(s, 0) for s, _ in sums[:3]) / pos if pos > 0 else 0.0,
            "ex_top1": _drop(1), "ex_top3": _drop(3), "top_pools": [(p, s, len(by_pool[p])) for s, p in sums[:3]]}


def _pct(x):
    return "   -  " if x is None else f"{x * 100:+6.1f}"


def render(trades, fires, bands, offsets, holds, n_pools):
    out = [f"ABS-MOVE LEAD CHECK  pools {n_pools}  guard: pull_guard {'ON' if fl.PULL_GUARD else 'OFF'} "
           f"(min SOL {fl.MIN_SOL_RES:g}, trap <= {1 - fl.PULL_DROP_FRAC:.0%} of SOL at N), artifact drop "
           f"{'ON' if fl.DROP_ARTIFACTS else 'OFF'}  |  mid-to-mid, untouched pools: hypothesis only"]
    for band in bands:
        lab = f"{band[0]*100:.0f}-{'inf' if band[1] == float('inf') else f'{band[1]*100:.0f}'}%"
        for d in ("up", "down", "all"):
            dirs = ("up", "down") if d == "all" else (d,)
            nf = sum(len(fires.get((band, x), ())) for x in dirs)
            fp = len({p for x in dirs for p, _ in fires.get((band, x), ())})
            out.append("")
            out.append(f"== band {lab}  {d.upper()}  fires {nf} in {fp} pools ==")
            out.append("entry hold     n pools tok   mean  median  win% rug%  poolavg  ex-top1 ex-top3  top1% top3%")
            for off in offsets:
                for h in holds:
                    rows = [t for x in dirs for t in trades.get((band, x, off, h), [])]
                    b = breadth(rows)
                    if not b["n"]:
                        out.append(f"N+{off}   h{h:<3}     0")
                        continue
                    out.append(f"N+{off}   h{h:<3} {b['n']:5d} {b['pools']:5d} {b['tokens']:3d} {_pct(b['mean'])} "
                               f"{_pct(b['median'])} {b['win']:5.0f} {b['rug']:4.0f}  {_pct(b['pool_mean'])}   "
                               f"{_pct(b['ex_top1'])}  {_pct(b['ex_top3'])}  {b['top1_share']:5.0f} {b['top3_share']:5.0f}")
        rows = [t for x in ("up", "down") for t in trades.get((band, x, offsets[0], holds[-1]), [])]
        b = breadth(rows)
        if b["n"]:
            out.append(f"top pools at N+{offsets[0]} h{holds[-1]} (pool, summed ret, trades): "
                       + "; ".join(f"{p[:8]}.. {s * 100:+.0f}% x{k}" for p, s, k in b["top_pools"]))
    out.append("")
    out.append("Read: a lead is broad if poolavg and ex-top3 stay positive and top3% is well under 100; it survives "
               "feed lag if N+2/N+3 keep a positive median.")
    return "\n".join(out)


def _holds(s):
    if "-" in s:
        a, b = s.split("-")
        return tuple(range(int(a), int(b) + 1))
    return tuple(int(x) for x in s.split(","))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tradingbot.absmove_lead", description=__doc__.split("\n")[0])
    ap.add_argument("--flows", required=True)
    ap.add_argument("--bands", default="0.2,0.3", help="band edges; last band is open (0.2,0.3 = 20-30%%, 30%%+)")
    ap.add_argument("--offsets", default="1,2,3", help="entry at the front of N+k")
    ap.add_argument("--holds", default="1-6")
    ap.add_argument("--min-sol-res", type=float, default=20.0)
    ap.add_argument("--cost-pct", type=float, default=fl.DEFAULT_COST_PCT)
    ap.add_argument("--no-pull-guard", action="store_true")
    a = ap.parse_args(argv)
    edges = sorted(float(x) for x in a.bands.split(",") if x.strip())
    bands = list(zip(edges, edges[1:] + [float("inf")]))
    offsets = tuple(int(x) for x in a.offsets.split(","))
    holds = _holds(a.holds)
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = (not a.no_pull_guard), True, a.min_sol_res
        metas, have = fl.flows_from_file(a.flows)
        trades, fires = collect(have, metas, bands, offsets, holds, a.cost_pct / 100.0)
        text = render(trades, fires, bands, offsets, holds, len(metas))
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    print(text, flush=True)
    return text


if __name__ == "__main__":
    main()
