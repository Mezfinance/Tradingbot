"""12-14 (Jerome: 'add 200% margin cover?'): the half-year book at margin = 1x / 1.5x / 2x notional, same notional
(10% of NAV), isolated. Liquidation when the 7-day path (+5% wick) reaches margin/notional - 2.5% (1x +97.5% -> about
+88% close, 1.5x +147.5%, 2x +197.5%); a liquidation loses the whole margin. More margin = fewer liquidations but
less free capital: trades skipped for lack of room and peak margin in use vs NAV are printed. Row 'stop +50%' =
1x margin, cover at +50% (no re-entry), for comparison. Information only; the live rule is unchanged.
Run: python s1_margin.py [TRADES=cex/s1_trades.json] [--nav 300000] [--out margin.txt]"""
import os, statistics, sys, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import s1_capacity as C
from s1_sizing import sets
from s1_halves import load, half_of, edge_paths, H

def run(tr, P, nav0, margin, stop=None):
    w0 = C.W; C.W = w0 * margin                     # replay sizes notional = W x lev x NAV; lev = 1/margin keeps it 10%
    try: r = C.replay(tr, P, nav0, 1.0 / margin, stop, 0.5, True)
    finally: C.W = w0
    start = min(int(t["ts"]) // H for t in tr); by = {}; prev = nav0
    for i, v in enumerate(r["navs"]):
        d = by.setdefault(half_of((start + i) * H), {"s": prev, "e": v}); d["e"] = v; prev = v
    return {h: d["e"] / d["s"] - 1 for h, d in by.items()}, r

def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    path = args[0] if args else "cex/s1_trades.json"
    nav = float(sys.argv[sys.argv.index("--nav") + 1]) if "--nav" in sys.argv else 3e5
    out = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else "margin.txt"
    tr = sets(load(path))["live four (now)"]; P = C.prep(tr); P3 = edge_paths(P, 0.75)
    rows = [("margin 1x (now)", 1.0, None), ("margin 1.5x", 1.5, None), ("margin 2x", 2.0, None), ("1x + stop +50%", 1.0, 0.5)]
    res = [(lab, run(tr, P, nav, m, s), run(tr, P3, nav, m, s)) for lab, m, s in rows]
    halves = sorted({h for _, (hr, _), _ in res for h in hr})
    L = [f"Margin cover test: {len(tr)} trades {time.strftime('%Y-%m-%d', time.gmtime(tr[0]['ts']))} .. "
         f"{time.strftime('%Y-%m-%d', time.gmtime(tr[-1]['ts']))}, ${nav:,.0f} Bybit + Gate, notional 10% of NAV, compounded", "",
         "book return by half-year, raw / 3/4 edge (%)", f"{'half':7} " + " ".join(f"{lab:>20}" for lab, *_ in res)]
    for h in halves:
        L.append(f"{h:7} " + " ".join(f"{a[0].get(h, 0)*100:>+9.1f} /{b[0].get(h, 0)*100:>+8.1f}" for _, a, b in res))
    L += ["", f"{'':18} {'CAGR raw':>9} {'DD raw':>7} {'CAGR 3/4':>9} {'DD 3/4':>7} {'liqs':>5} {'skipped':>8} {'peak margin/NAV':>16}"]
    for lab, (_, a), (_, b) in res:
        L.append(f"{lab:18} {a['cagr']*100:>+8.0f}% {a['dd']*100:>6.0f}% {b['cagr']*100:>+8.0f}% {b['dd']*100:>6.0f}% "
                 f"{a['liq']:>5} {a['skipped']:>8} {a['peak_margin']*100:>15.0f}%")
    for lab, (_, a), _ in res:
        names = [f"{tr[i].get('key', '?')} {time.strftime('%Y-%m', time.gmtime(tr[i]['ts']))}" for i in a["liq_ids"]]
        L.append(f"liquidated, {lab} (raw): " + (", ".join(names) or "none"))
    # concurrent open shorts (every trade held its full 168 h; liquidations close earlier, so this is an upper bound)
    import collections
    cnt = collections.Counter(); byh = {}
    for t in tr:
        h0 = int(t["ts"]) // H
        for h in range(h0, h0 + 168): cnt[h] += 1
    for h, c in cnt.items(): byh.setdefault(half_of(h * H), []).append(c)
    L += ["", "concurrent open shorts (hours with >= 1 open; full 7-day hold each)",
          f"{'half':7} {'median':>6} {'p90':>4} {'max':>4} {'%hrs >=5':>9} {'%hrs >=8':>9}"]
    for h in sorted(byh):
        v = sorted(byh[h]); L.append(f"{h:7} {statistics.median(v):>6.0f} {v[int(len(v)*0.9)]:>4} {v[-1]:>4} "
                                     f"{sum(x >= 5 for x in v)/len(v)*100:>8.0f}% {sum(x >= 8 for x in v)/len(v)*100:>8.0f}%")
    allv = sorted(cnt.values()); L.append(f"{'all':7} {statistics.median(allv):>6.0f} {allv[int(len(allv)*0.9)]:>4} {allv[-1]:>4} "
                                          f"{sum(x >= 5 for x in allv)/len(allv)*100:>8.0f}% {sum(x >= 8 for x in allv)/len(allv)*100:>8.0f}%")
    txt = "\n".join(L) + "\n"; tmp = out + ".tmp"; open(tmp, "w").write(txt); os.replace(tmp, out); print(txt)

if __name__ == "__main__":
    main()
