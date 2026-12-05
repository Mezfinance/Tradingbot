"""Arb feasibility for hand-made pumpswap mints (12-05, Jerome: atomic arb between a hand-made pool and another pool
of the same mint). Read only, stdlib, watch.db only, no API.

  1) how many hand-made pumpswap mints (mint not ending 'pump') have a second pool of the same mint in watch.db,
     on which dex, and how deep (GeckoTerminal liquidity at 60 min) both sides are;
  2) for mints with two pools, the price gap between them from GeckoTerminal snapshots taken within --max-dt s of
     each other (snapshot time = created + age). Snapshot prices are coarse (GT lags), so the gap is a rough upper
     bound on what an atomic arb would see; an arb also pays both pools' fees (~0.25-1% round trip).
watch.db only holds pools GeckoTerminal listed as new since the watcher started, so a second pool created before
that is missed; the pool count is a lower bound.

    python second_pool.py --db /data/watch.db --days 30 > second_pool.out 2>&1
"""
import argparse
import json
import sqlite3
import statistics
import time
from collections import Counter, defaultdict


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--days", type=float, default=30)
    ap.add_argument("--max-dt", type=float, default=300)
    a = ap.parse_args()
    db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=60)
    since = time.time() - a.days * 86400
    hm = {m for (m,) in db.execute("SELECT DISTINCT mint FROM watch_pools WHERE dex='pumpswap' AND created_ts >= ?",
                                   (since,)) if m and not m.endswith("pump")}
    print(f"hand-made pumpswap mints, last {a.days:g} d: {len(hm)}")
    pools = defaultdict(list)
    for pool, mint, dex, cts in db.execute("SELECT pool, mint, dex, created_ts FROM watch_pools"):
        if mint in hm:
            pools[mint].append((pool, dex, cts))
    multi = {m: ps for m, ps in pools.items() if len(ps) > 1}
    print(f"with a second pool of the same mint (any dex, any time): {len(multi)} ({len(multi)/max(1,len(hm))*100:.2f}%)")
    pairs = Counter()
    for ps in multi.values():
        pairs[" + ".join(sorted(d for _, d, _ in ps))] += 1
    for k, n in pairs.most_common(12):
        print(f"  {n:5d}  {k}")

    def snaps(pool, cts):
        out = []
        for age, data in db.execute("SELECT age_min, data FROM watch_snaps WHERE pool=?", (pool,)):
            d = json.loads(data) if data else {}
            if isinstance(d, dict) and d.get("price"):
                out.append((cts + age * 60, d["price"], d.get("liq")))
        return out
    gaps, liqs = [], []
    for m, ps in multi.items():
        s = {p: snaps(p, c) for p, _, c in ps}
        hp = [p for p, d, _ in ps if d == "pumpswap"]
        for h in hp:
            for o, d, _ in ps:
                if o == h:
                    continue
                for t1, p1, l1 in s[h]:
                    best = min(s[o], key=lambda x: abs(x[0] - t1), default=None)
                    if best and abs(best[0] - t1) <= a.max_dt and best[1] > 0:
                        gaps.append(abs(p1 / best[1] - 1))
                        liqs.append((l1, best[2]))
    print(f"\nsnapshot pairs within {a.max_dt:g}s: {len(gaps)}")
    if gaps:
        gs = sorted(gaps)
        q = lambda p: gs[min(len(gs) - 1, int(p * len(gs)))] * 100
        print(f"price gap %: median {q(0.5):.2f}  p75 {q(0.75):.2f}  p90 {q(0.9):.2f}  max {gs[-1]*100:.1f}; "
              f"share > 1%: {sum(g > 0.01 for g in gs)/len(gs)*100:.0f}%")
        l2 = [min(x for x in l if x) for l in liqs if all(l)]
        if l2:
            print(f"shallower side's liquidity (USD): median {statistics.median(l2):,.0f}")


if __name__ == "__main__":
    main()
