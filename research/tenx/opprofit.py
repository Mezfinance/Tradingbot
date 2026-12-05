"""How much does a pumpswap hand-made pool operator make? (12-05, Jerome: "how much money does the average operator
make per day by operating pools and pulling liquidity when retail buys come in".) Read only, watch.db, free.

Accounting. On a pull the operator withdraws the pool's SOL. Pool SOL at the pull = seed + every buy - every sell
(LP fees stay in the pool), so  operator gain on a pulled pool = SOL pulled - seed SOL - the operator's own net buys
= the net SOL every OTHER wallet left in the pool (retail + bots), plus fees. Wash wallets we can't tie to the
operator count as "others", so  SOL pulled - seed  is an upper bound on the gain; their tokens are worthless after.

Data:
  * watch_launch_live: every scored hand-made pool (creator, create_ts, sol_at_decide = pool SOL at second 4, used
    as the seed; it includes the first seconds' buys, so the gain is understated slightly; pulled_ts if the scorer
    saw a pull while tracking it)
  * watch_pulls: exact LP withdrawals (SOL out, puller wallet) for earlier pools of repeat creators (the enricher's
    operator check), i.e. a sample biased toward serial operators, which is the population asked about
  * watch_wallets: creator funders (to merge creators into clusters that share a funder)

Prints: pools per creator / cluster per day; pull rate; per pulled pool SOL out, seed and gain (median/mean/p90);
per operator per day (pools/day x pull share x gain) median/mean; top-10 operators' share of pools and of gain; and
the market total per day (all scored pools/day x pull share x mean gain), with the SOL price from watch_market.

    python opprofit.py --db /data/watch.db > opprofit.out
"""
import argparse
import sqlite3
from collections import Counter, defaultdict


def q(xs, f):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(f * len(xs)))] if xs else 0.0


def line(xs, unit="SOL"):
    if not xs:
        return "n 0"
    return (f"n {len(xs):5d}  median {q(xs, .5):8.2f}  mean {sum(xs)/len(xs):8.2f}  p10 {q(xs, .1):8.2f}  "
            f"p90 {q(xs, .9):8.2f} {unit}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--days", type=float, default=30)
    a = ap.parse_args()
    c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    end = c.execute("SELECT MAX(create_ts) FROM watch_launch_live").fetchone()[0] or 0
    start = end - a.days * 86400
    rows = c.execute("SELECT pool, creator, create_ts, sol_at_decide, peak_sol, pulled_ts, liquid FROM watch_launch_live "
                     "WHERE create_ts >= ? AND creator IS NOT NULL", (start,)).fetchall()
    span_d = max((end - min(r[2] for r in rows)) / 86400, 1e-9) if rows else 1
    funder = {w: f for w, f in c.execute("SELECT wallet, funder FROM watch_wallets WHERE funder IS NOT NULL")}
    pulls = {p: (ts, by, so) for p, ts, by, so in c.execute(
        "SELECT pool, pull_ts, by, sol_out FROM watch_pulls WHERE pull_ts IS NOT NULL AND sol_out IS NOT NULL")}
    mk = [v for (v,) in c.execute("SELECT sol_usd FROM watch_market WHERE sol_usd > 0 AND ts >= ?", (start,))]
    sol_usd = q(mk, .5) if mk else 0

    print(f"window: last {span_d:.1f} days of scored hand-made pools: {len(rows)} pools "
          f"({len(rows)/span_d:.0f}/day), {len({r[1] for r in rows})} creators; SOL/USD median {sol_usd:.0f}")

    # clusters: creators sharing a funder (from cached wallet origins); creators without a cached funder stand alone
    cl = {}
    for r in rows:
        cr = r[1]
        cl[cr] = funder.get(cr) or cr
    by_cr, by_cl = Counter(r[1] for r in rows), Counter(cl[r[1]] for r in rows)
    pulled_cr = Counter(r[1] for r in rows if r[5])
    print(f"\npools per creator over the window: {line(list(by_cr.values()), 'pools')}")
    print(f"pools per creator per day (creators with >= 2 pools): "
          f"{line([v/span_d for v in by_cr.values() if v >= 2], '/day')}")
    print(f"clusters (creators merged on a shared funder, where known): {len(by_cl)}; pools per cluster per day: "
          f"{line([v/span_d for v in by_cl.values() if v >= 2], '/day')}")
    top_cr = by_cr.most_common(10)
    print(f"top-10 creators: {sum(v for _, v in top_cr)} pools = {100*sum(v for _, v in top_cr)/max(len(rows),1):.1f}% "
          f"of all pools; top-10 clusters {100*sum(v for _, v in by_cl.most_common(10))/max(len(rows),1):.1f}%")
    for cr, v in top_cr:
        print(f"    {cr[:8]}  {v:5d} pools ({v/span_d:5.1f}/day), scorer saw a pull on {100*pulled_cr[cr]/v:3.0f}%")
    pr = sum(1 for r in rows if r[5]) / max(len(rows), 1)
    print(f"\nscorer-seen pull share: {100*pr:.1f}% of pools (only pulls seen while the scorer tracked the pool, a floor)")

    # exact pulls
    seed = {r[0]: r[3] for r in rows}
    creator_of = {r[0]: r[1] for r in rows}
    rec = []
    for pool, (ts, by, so) in pulls.items():
        s = seed.get(pool)
        if s is None:
            continue
        cr = creator_of.get(pool)
        rec.append((pool, cr, so, s, so - s, by == cr))
    pk = [(r[4] or 0) - (r[3] or 0) for r in rows if r[5] and r[4] and r[3]]
    print(f"\nscorer-pulled pools, peak pool SOL - seed (upper bound on what was there to pull): {line(pk)}")
    print(f"\nEXACT LP PULLS (watch_pulls, earlier pools of repeat creators, in window): {len(rec)}")
    if rec:
        print(f"  SOL pulled out:              {line([x[2] for x in rec])}")
        print(f"  seed (pool SOL at second 4): {line([x[3] for x in rec])}")
        print(f"  GAIN = pulled - seed:        {line([x[4] for x in rec])}")
        print(f"  share with gain > 0: {100*sum(x[4] > 0 for x in rec)/len(rec):.0f}%; puller is the creator: "
              f"{100*sum(x[5] for x in rec)/len(rec):.0f}%")
        gain_cr = defaultdict(list)
        for x in rec:
            gain_cr[x[1]].append(x[4])
        mean_gain = sum(x[4] for x in rec) / len(rec)
        med_gain = q([x[4] for x in rec], .5)
        # per operator per day: own pools/day x own pull share x gain (own mean gain where it has >= 3 exact pulls)
        per_op = []
        for cr, v in by_cr.items():
            if v < 2:
                continue
            g = gain_cr.get(cr)
            gm = sum(g) / len(g) if g and len(g) >= 3 else mean_gain
            share = pulled_cr[cr] / v if pulled_cr[cr] else pr
            per_op.append((cr, v / span_d * share * gm))
        print(f"\nPER OPERATOR PER DAY (creators with >= 2 pools; pools/day x pull share x gain per pull):")
        print(f"  {line([x[1] for x in per_op], 'SOL/day')}")
        if sol_usd:
            print(f"  in USD: median ${q([x[1] for x in per_op], .5)*sol_usd:,.0f}/day, "
                  f"mean ${sum(x[1] for x in per_op)/max(len(per_op),1)*sol_usd:,.0f}/day")
        tot = sum(max(x[1], 0) for x in per_op)
        top = sorted(per_op, key=lambda x: -x[1])[:10]
        print(f"  top-10 operators' share of positive operator gain: {100*sum(x[1] for x in top)/max(tot,1e-9):.0f}%")
        for cr, d in top:
            n_ex = len(gain_cr.get(cr, []))
            print(f"    {cr[:8]}  {d:7.1f} SOL/day  ({by_cr[cr]/span_d:5.1f} pools/day, exact pulls {n_ex})")
        day_pools = len(rows) / span_d
        print(f"\nMARKET TOTAL (scored pools/day {day_pools:.0f} x pull share {100*pr:.1f}% x gain per pull):")
        for lab, g in (("mean", mean_gain), ("median", med_gain)):
            t = day_pools * pr * g
            print(f"  at the {lab} gain {g:.2f} SOL: {t:,.0f} SOL/day" + (f" (${t*sol_usd:,.0f}/day)" if sol_usd else ""))
        print("  (pull share is a floor: the scorer stops tracking after a while, so later pulls are missed; the exact-")
        print("   pull sample is serial operators only. Retail one-off net into pools in the first 3 min was ~1.7 SOL/pool.)")
    else:
        print("  none in the window; peak_sol - seed on scorer-pulled pools as a fallback:")
        g = [(r[4] or 0) - (r[3] or 0) for r in rows if r[5] and r[4] and r[3]]
        print(f"  peak - seed on pulled pools: {line(g)}")


if __name__ == "__main__":
    main()
