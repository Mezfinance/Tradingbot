"""Capacity ceiling for a $6k/day strategy in hand-made pumpswap pools (12-05, Jerome). Read only, stdlib, no API.

From watch.db (GeckoTerminal snapshots + 5-min candles of each pool's first 25 h), pumpswap pools split into
hand-made (mint not ending 'pump') and graduations, last --days:
  1) pools per day and their 24 h volume (USD and SOL) by liquidity at 60 min: total flow a strategy could take
     a share of (GeckoTerminal volume includes wash trades, so this is an upper bound);
  2) 20-30% and 30%+ five-minute down candles per day (an upper bound on single-slot dips) and the dollar size
     of 0.5% of each pool's SOL side at the candle (liquidity / 2 x 0.5%);
  3) what that implies per day at a given net edge per trade (--edges, % of trade).
watch.db only sees pools GeckoTerminal lists; compare 'pools/day' with the shred box (~4,000 fresh hand-made/day in
capture A) to see the coverage.

    python capacity.py --db /data/watch.db --days 30 > capacity.out 2>&1
"""
import argparse
import json
import sqlite3
import statistics
import time

BUCKETS = [(0, 1e4, "<10k"), (1e4, 5e4, "10-50k"), (5e4, 2e5, "50-200k"), (2e5, 1e18, ">=200k")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--days", type=float, default=30)
    ap.add_argument("--edges", default="0.7,1.5,3")
    ap.add_argument("--frac", type=float, default=0.005, help="trade size as a share of the pool's SOL side")
    a = ap.parse_args()
    db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=60)
    since = time.time() - a.days * 86400
    r = db.execute("SELECT sol_usd FROM watch_market WHERE sol_usd > 0 ORDER BY ts DESC LIMIT 1").fetchone()
    sol = r[0] if r else 150.0
    rows = db.execute(
        """SELECT p.mint, p.created_ts, p.ohlcv, s1.data, s2.data FROM watch_pools p
           LEFT JOIN watch_snaps s1 ON s1.pool=p.pool AND s1.age_min=60
           LEFT JOIN watch_snaps s2 ON s2.pool=p.pool AND s2.age_min=1440
           WHERE p.dex='pumpswap' AND p.created_ts >= ?""", (since,)).fetchall()
    if not rows:
        print("no pumpswap pools in the window"); return
    span = max(1.0, (max(x[1] for x in rows) - min(x[1] for x in rows)) / 86400)
    print(f"pumpswap pools in watch.db, last {a.days:g} d (span {span:.1f} d); SOL ${sol:.0f}; "
          f"size = {a.frac*100:g}% of pool SOL side")
    edges = [float(e) for e in a.edges.split(",")]
    for kind in ("handmade", "graduation"):
        sel = [x for x in rows if (not (x[0] or "").endswith("pump")) == (kind == "handmade")]
        print(f"\n=== {kind}: {len(sel)} pools ({len(sel)/span:.0f}/day) ===")
        print("liq@60m     pools/day  vol24 USD/day   vol24 SOL/day  med vol24/pool | 20-30% cndl/day  30%+/day  "
              "med 0.5% trade $")
        tot_v = tot_d = 0.0
        dip_trades = []
        for lo, hi, lab in BUCKETS + [(None, None, "unknown")]:
            g = []
            for mint, cts, ohlcv, d60, d1440 in sel:
                s60 = json.loads(d60) if d60 else {}
                s24 = json.loads(d1440) if d1440 else {}
                liq = s60.get("liq") if isinstance(s60, dict) else None
                if lo is None:
                    if liq is not None:
                        continue
                elif liq is None or not (lo <= liq < hi):
                    continue
                g.append((liq, (s24.get("vol_h24") if isinstance(s24, dict) else None) or 0.0, ohlcv))
            if not g:
                continue
            vol = sum(v for _, v, _ in g)
            d23 = d30 = 0
            trades = []
            for liq, _, ohlcv in g:
                for c in (json.loads(ohlcv) if ohlcv else []):
                    o, lo_ = c[1], c[3]
                    if not o or not lo_ or o <= 0:
                        continue
                    f = 1 - lo_ / o
                    if 0.2 <= f < 0.3:
                        d23 += 1
                        if liq:
                            trades.append(liq / 2 * a.frac)
                    elif f >= 0.3:
                        d30 += 1
            tot_v += vol
            tot_d += d23
            dip_trades += trades
            med = statistics.median(trades) if trades else 0.0
            print(f"{lab:10} {len(g)/span:9.0f}  {vol/span:13,.0f}  {vol/span/sol:13,.0f}  "
                  f"{statistics.median([v for _, v, _ in g]):13,.0f} | {d23/span:14.1f} {d30/span:9.1f}  {med:12,.0f}")
        print(f"total      vol24 ${tot_v/span:,.0f}/day ({tot_v/span/sol:,.0f} SOL); 20-30% candles {tot_d/span:.0f}/day")
        if dip_trades:
            notional = sum(dip_trades) / span
            print(f"if every 20-30% candle were a tradable dip at {a.frac*100:g}% of pool SOL: ${notional:,.0f}/day traded; "
                  + ", ".join(f"net {e:g}% -> ${notional*e/100:,.0f}/day" for e in edges))
        print(f"$6,000/day needs ${6000/(edges[0]/100):,.0f}/day traded at {edges[0]:g}% net "
              f"(= {6000/(edges[0]/100)/max(tot_v/span, 1)*100:.0f}% of this group's volume), "
              f"${6000/(edges[-1]/100):,.0f} at {edges[-1]:g}%")


if __name__ == "__main__":
    main()
