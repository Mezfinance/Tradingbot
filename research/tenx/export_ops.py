"""Operator facts for research/tenx/opscript.py (12-07). Read only, free, runs where a watch.db copy is (the helper
machine after research/cglisting/export_seen.py downloaded the newest backup to /tmp/wh/watch.db).

Writes {pool: {creator, funder, name, symbol, created_ts, pulled_ts, liquid, sol_at_decide}} for every hand-made
pumpswap pool (dex 'pumpswap', mint not ending 'pump'): creator from watch_creators (else watch_launch_live), the
creator's funder from watch_wallets, name from watch_pools, symbol from watch_pools.info when present, pull time and
seed SOL from watch_launch_live (pulled_ts 0 = scored and not pulled, null = never scored). Also prints how many
pools each creator / funder runs, so the coverage of --by funder is visible before the study.

    python export_ops.py --db /tmp/wh/watch.db --out /tmp/wh/ops.json.gz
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


if __name__ == "__main__":
    main()
