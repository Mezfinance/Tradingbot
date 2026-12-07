"""Operator facts for research/tenx/opscript.py (12-07). Read only, free, runs where a watch.db copy is (the helper
machine after research/cglisting/export_seen.py downloaded the newest backup to /tmp/wh/watch.db).

Writes {pool: {creator, funder, name, symbol, created_ts, pulled_ts, liquid, sol_at_decide}} for every hand-made
pumpswap pool (dex 'pumpswap', mint not ending 'pump'): creator from watch_creators (else watch_launch_live), the
creator's funder from watch_wallets, name from watch_pools, symbol from watch_pools.info when present, pull time and
seed SOL from watch_launch_live (pulled_ts 0 = scored and not pulled, null = never scored). Also prints how many
pools each creator / funder runs, so the coverage of --by funder is visible before the study.

    python export_ops.py --db /tmp/wh/watch.db --out /tmp/wh/ops.json.gz

Also prints a sizing table for a targeted fetch of repeat operators over the last --days (operators with 2/3/5/10/20+
pools and the top 50/100/200 by creator and by funder, pools and credits at --credits-per-pool), and with --pools-out
writes the chosen pool list (--pools-by, --min-pools, --top) for research/gradflows/fetch_grad.py --pools.
"""
import argparse
import gzip
import json
import sqlite3
from collections import Counter


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=float, default=56, help="window for the targeted-fetch sizing table")
    ap.add_argument("--pools-out", help="write the selected repeat operators' pools (one per line) for fetch_grad --pools")
    ap.add_argument("--pools-by", choices=("creator", "funder"), default="creator")
    ap.add_argument("--min-pools", type=int, default=3)
    ap.add_argument("--top", type=int, default=0, help="only the N operators with the most pools (0 = all)")
    ap.add_argument("--credits-per-pool", type=float, default=71.0)
    a = ap.parse_args(argv)
    c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    pools = {}
    for pool, mint, name, cts, info in c.execute(
            "SELECT pool, mint, name, created_ts, info FROM watch_pools WHERE dex='pumpswap'"):
        if str(mint or "").endswith("pump"):
            continue
        sym = None
        try:
            sym = (json.loads(info) or {}).get("symbol") if info else None
        except (TypeError, ValueError):
            pass
        pools[pool] = {"name": name, "symbol": sym, "created_ts": cts}
    if "watch_launch_live" in tables:
        for pool, cr, pt, liq, sd in c.execute(
                "SELECT pool, creator, pulled_ts, liquid, sol_at_decide FROM watch_launch_live"):
            d = pools.setdefault(pool, {})
            d.update({"creator": cr, "pulled_ts": pt, "liquid": liq, "sol_at_decide": sd})
    if "watch_creators" in tables:
        for pool, cr in c.execute("SELECT pool, creator FROM watch_creators WHERE creator IS NOT NULL"):
            if pool in pools:
                pools[pool]["creator"] = cr
    funder = {}
    if "watch_wallets" in tables:
        funder = {w: f for w, f in c.execute("SELECT wallet, funder FROM watch_wallets WHERE funder IS NOT NULL")}
    for d in pools.values():
        d["funder"] = funder.get(d.get("creator"))
    with gzip.open(a.out, "wt") as fh:
        json.dump(pools, fh)
    cr = Counter(d.get("creator") for d in pools.values() if d.get("creator"))
    fu = Counter(d.get("funder") for d in pools.values() if d.get("funder"))
    print(f"wrote {len(pools)} pools -> {a.out}")
    print(f"  with creator {sum(cr.values())} ({len(cr)} creators; {sum(1 for v in cr.values() if v >= 2)} run 2+ "
          f"pools, {sum(v for v in cr.values() if v >= 2)} pools)")
    print(f"  with creator funder {sum(fu.values())} ({len(fu)} funders; {sum(1 for v in fu.values() if v >= 2)} "
          f"fund 2+ creators' pools, {sum(v for v in fu.values() if v >= 2)} pools)")
    print("  top creators: " + ", ".join(f"{k[:8]} {v}" for k, v in cr.most_common(8)))
    print("  top funders:  " + ", ".join(f"{k[:8]} {v}" for k, v in fu.most_common(8)))
    # targeted fetch sizing (12-07): every pool of repeat operators in the last --days, by creator and by funder
    import time
    since = time.time() - a.days * 86400
    recent = {p: d for p, d in pools.items() if (d.get("created_ts") or 0) >= since}
    print(f"\nlast {a.days:g} d: {len(recent)} hand-made pools, {sum(1 for d in recent.values() if d.get('creator'))} "
          f"with a creator, {sum(1 for d in recent.values() if d.get('funder'))} with a creator funder")
    sel = {}
    for key in ("creator", "funder"):
        cnt = Counter(d.get(key) for d in recent.values() if d.get(key))
        print(f"  by {key}: operators with N+ pools -> pools, credits at {a.credits_per_pool:g}/pool")
        for n in (2, 3, 5, 10, 20):
            ps = sum(v for v in cnt.values() if v >= n)
            print(f"    {n:>3}+ : {sum(1 for v in cnt.values() if v >= n):6d} operators  {ps:7d} pools  "
                  f"~{ps * a.credits_per_pool:,.0f} credits")
        for top in (50, 100, 200):
            ps = sum(v for _k, v in cnt.most_common(top))
            print(f"    top {top:>3}: {ps:7d} pools  ~{ps * a.credits_per_pool:,.0f} credits")
        if key == a.pools_by:
            keep = {k for k, v in cnt.items() if v >= a.min_pools}
            if a.top:
                keep &= {k for k, _v in cnt.most_common(a.top)}
            sel = {p: d for p, d in recent.items() if d.get(key) in keep}
    if a.pools_out:
        with open(a.pools_out, "w") as fh:
            for p, d in sorted(sel.items(), key=lambda kv: kv[1].get("created_ts") or 0):
                fh.write(f"{p}\n")
        print(f"\nwrote {len(sel)} pools of {a.pools_by}s with >= {a.min_pools} pools"
              f"{f' (top {a.top})' if a.top else ''} -> {a.pools_out} (~{len(sel) * a.credits_per_pool:,.0f} credits)")


if __name__ == "__main__":
    main()
