"""Which other 'discovery' events do we have timestamps for, and when do they hit hand-made pumpswap pools?
(12-05, Jerome: "what are the other metrics? When does Jupiter get a price for the pools?")

Free, read-only on watch.db (run on the bot machine). For every hand-made pumpswap pool (dex 'pumpswap', mint not
ending 'pump') it finds the first time its mint shows up in each list the enricher polls into watch_lists:
  dex:*                DexScreener lists (paid boosts, paid token profiles, ...), polled every ~120 s
  gecko:trending_5m/1h GeckoTerminal trending, polled every ~600 s
  jup:trending_1h      Jupiter top trending, polled with the macro sources
and prints, per list: how many pools ever appear, pool age at first appearance (seen - created; upper bound by the
poll gap), how many land inside the first 180 s (the per-tx flows window), and the scorer's pull share for those
pools vs all scored pools. Also: share of pools first seen on GeckoTerminal (reference), and the Jupiter enrichment
(taken at 15+ min, so it says whether Jupiter routes the pool, not when it started).

    python list_events.py --db /data/watch.db
"""
import argparse
import json
import sqlite3
from collections import defaultdict


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    a = ap.parse_args(argv)
    con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    pools = {}
    for pool, mint, ct, st in con.execute(
            "SELECT pool, mint, created_ts, seen_ts FROM watch_pools WHERE dex='pumpswap'"):
        if mint and not mint.endswith("pump"):
            pools.setdefault(mint, (pool, ct, st))
    print(f"hand-made pumpswap pools: {len(pools)}")
    pulled = {}
    if "watch_launch_live" in tables:
        pulled = {p: bool(t) for p, t in con.execute("SELECT pool, pulled_ts FROM watch_launch_live")}
    scored = [pools[m][0] for m in pools if pools[m][0] in pulled]
    base = sum(pulled[p] for p in scored) / max(1, len(scored))
    print(f"scored by the launch scorer: {len(scored)}, pulled {100*base:.1f}%")
    ga = [st - ct for _, ct, st in pools.values()]
    print(f"GeckoTerminal new_pools (reference): age med {pct(ga,.5):.0f} s, p10 {pct(ga,.1):.0f}, p90 {pct(ga,.9):.0f}")

    lo = min(ct for _, ct, _ in pools.values()) - 60 if pools else 0
    first = defaultdict(dict)  # list -> mint -> first ts
    for ts, lst, mint in con.execute("SELECT ts, list, mint FROM watch_lists WHERE ts >= ?", (lo,)):
        if mint in pools:
            d = first[lst]
            if mint not in d or ts < d[mint]:
                d[mint] = ts
    lists = [r[0] for r in con.execute("SELECT DISTINCT list FROM watch_lists")]
    print(f"\nlists in watch_lists: {', '.join(sorted(lists))}")
    print(f"\n{'list':28s} {'pools':>6s} {'share':>7s}  age at first appearance (s): p10    med    p90   "
          f"<=180s   pulled% (scored)")
    for lst in sorted(lists):
        d = first.get(lst, {})
        ages = [ts - pools[m][1] for m, ts in d.items()]
        sc = [pools[m][0] for m in d if pools[m][0] in pulled]
        pr = 100 * sum(pulled[p] for p in sc) / len(sc) if sc else float("nan")
        print(f"{lst:28s} {len(d):6d} {100*len(d)/max(1,len(pools)):6.2f}%  {pct(ages,.1):27.0f} {pct(ages,.5):6.0f} "
              f"{pct(ages,.9):6.0f}   {sum(1 for x in ages if x <= 180):6d}   {pr:5.1f}% (n {len(sc)})")

    if "watch_enrich" in tables:
        cols = [r[1] for r in con.execute("PRAGMA table_info(watch_enrich)")]
        kcol = "kind" if "kind" in cols else None
        if kcol:
            n = ok = 0
            for row in con.execute(f"SELECT pool, data FROM watch_enrich WHERE {kcol}='jupquote'"):
                try:
                    d = json.loads(row[1] or "{}")
                except ValueError:
                    continue
                if d:
                    n += 1
                    ok += bool(d.get("routable"))
            print(f"\nJupiter quote at 15-120 min (enricher 'jupquote', all pools it ran on): {ok} of {n} routable")
    print("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
