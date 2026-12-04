"""Scout for the deeper-venue dip study (12-04, Jerome). Read only, stdlib, no API calls, no Helius.

Question: do memecoin pools on Raydium (AMM v4 / CPMM / CLMM), Meteora (DLMM / DAMM) and Orca carry the
20-30% down moves the pumpswap dip rule buys, and how deep are they? Answered from what the watcher already
stored in watch.db (every new Solana pool GeckoTerminal lists, all dexes; launchpad bonding curves sampled):
  * depth: GeckoTerminal reserve_in_usd at the 60 min and 24 h snapshots,
  * activity: 24 h volume,
  * dip frequency: 5-minute candles of the pool's first 25 h (fetched only for pools with >= $5k 24 h volume).
    A candle whose low is 20-30% (or 30%+) under its open is counted. That is an UPPER BOUND on single-slot
    20-30% drops: a candle's fall can be spread over many slots. The real count needs slot data (step 2).

python3 research/deepdip/scout.py --db /data/watch.db [--days 30]
"""
import argparse
import json
import sqlite3
import statistics
import time

DEXES = ["pumpswap", "raydium", "raydium-cp", "raydium-clmm", "meteora", "meteora-damm-v2", "meteora-damm",
         "orca"]
LIQ_BUCKETS = [(0, 1e4, "<10k"), (1e4, 5e4, "10-50k"), (5e4, 2e5, "50-200k"), (2e5, 1e6, "200k-1M"),
               (1e6, 1e18, ">=1M")]


def q(vals, p):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    return vals[min(len(vals) - 1, int(p * len(vals)))]


def k(x):
    if x is None:
        return "     -"
    return f"{x/1e3:6.0f}k" if x < 1e6 else f"{x/1e6:5.1f}M"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--days", type=float, default=30)
    ap.add_argument("--all-dexes", action="store_true", help="every dex seen, not only the AMM venues")
    a = ap.parse_args()
    db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=60)
    db.row_factory = sqlite3.Row
    since = time.time() - a.days * 86400
    sol = db.execute("SELECT sol_usd FROM watch_market WHERE sol_usd > 0 ORDER BY ts DESC LIMIT 1").fetchone()
    sol_usd = sol[0] if sol else None
    counts = {r["dex"]: r["n"] for r in db.execute(
        "SELECT dex, COUNT(*) n FROM watch_pools WHERE created_ts >= ? GROUP BY dex ORDER BY n DESC", (since,))}
    dexes = list(counts) if a.all_dexes else [d for d in DEXES if d in counts] + \
        [d for d in counts if d not in DEXES and (d or "").split("-")[0] in ("raydium", "meteora", "orca")]
    print(f"watch.db pools created in the last {a.days:g} days; SOL ${sol_usd or 0:.0f}")
    print("all dexes: " + ", ".join(f"{d} {n}" for d, n in list(counts.items())[:25]))
    print()
    per = {}
    for dex in dexes:
        rows = db.execute(
            """SELECT p.pool, p.ohlcv, s1.data d60, s2.data d1440 FROM watch_pools p
               LEFT JOIN watch_snaps s1 ON s1.pool=p.pool AND s1.age_min=60
               LEFT JOIN watch_snaps s2 ON s2.pool=p.pool AND s2.age_min=1440
               WHERE p.dex=? AND p.created_ts >= ?""", (dex, since))
        out = []
        for r in rows:
            d60 = json.loads(r["d60"]) if r["d60"] else {}
            d1440 = json.loads(r["d1440"]) if r["d1440"] else {}
            c = json.loads(r["ohlcv"]) if r["ohlcv"] and r["ohlcv"] != "[]" else []
            b20 = b30 = 0
            for row in c:
                o, lo = row[1], row[3]
                if o and lo and o > 0:
                    dd = 1 - lo / o
                    if dd >= 0.3:
                        b30 += 1
                    elif dd >= 0.2:
                        b20 += 1
            hours = len(c) and max(1.0, (c[-1][0] - c[0][0]) / 3600 + 5 / 60)
            out.append({"liq60": d60.get("liq"), "liq1440": d1440.get("liq"), "vol24": d1440.get("vol_h24"),
                        "candles": bool(c), "b20": b20, "b30": b30, "hours": hours})
        per[dex] = out

    print("1) DEPTH AND ACTIVITY (USD; liquidity = GeckoTerminal reserve, both sides)")
    print("dex                 pools  w/candles  liq@60m med   p75    p90   liq@24h med   p75    p90   vol24 med   p90")
    for dex, out in per.items():
        l60 = [o["liq60"] for o in out]
        l24 = [o["liq1440"] for o in out]
        v = [o["vol24"] for o in out]
        print(f"{dex:18} {len(out):6d} {sum(o['candles'] for o in out):9d}    {k(q(l60,.5))} {k(q(l60,.75))} "
              f"{k(q(l60,.9))}     {k(q(l24,.5))} {k(q(l24,.75))} {k(q(l24,.9))}   {k(q(v,.5))} {k(q(v,.9))}")
    print()
    print("2) 5-MIN CANDLES WITH A 20-30% / 30%+ FALL FROM THE OPEN (first 25 h; upper bound on single-slot dips),")
    print("   by liquidity at 60 min. per pool-day = candles / pool-days of candles. SOL side ~ half the liquidity.")
    print("dex                liq@60m    pools  pool-days  20-30% cndl  per pool-day  30%+ cndl  pools w/ 20-30%")
    for dex, out in per.items():
        for lo, hi, lab in LIQ_BUCKETS:
            g = [o for o in out if o["candles"] and o["liq60"] is not None and lo <= o["liq60"] < hi]
            if not g:
                continue
            days = sum(o["hours"] for o in g) / 24
            n20 = sum(o["b20"] for o in g)
            print(f"{dex:18} {lab:9} {len(g):7d} {days:10.2f} {n20:11d} {n20/days if days else 0:12.2f} "
                  f"{sum(o['b30'] for o in g):10d} {sum(1 for o in g if o['b20']):12d}")
    if sol_usd:
        print()
        print(f"Reading: a pool with liquidity L USD holds ~L/2 of it in SOL. 0.5% of the SOL side is ~$250 at "
              f"$100k liquidity ({0.005*1e5/2/sol_usd:.1f} SOL); a $1k trade at 0.5% needs ~$400k liquidity.")


if __name__ == "__main__":
    main()
