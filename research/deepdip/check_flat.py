"""Are the deeper-venue flat holds real quiet pools or a fetch gap? Mac, free, reads deepdip/flows/*.jsonl.
Per file: pools, txs per pool, and for every 20-30% one-slot drop (vs the previous traded slot): traded slots in
the 10 slots before N, in N+1..N+3 and N+1..N+20, txs in slot N, the biggest sell in slot N as % of the SOL
vault, and seconds from the window start / to the window end (a dip at the edge would mean a clipped window)."""
import glob, json, statistics as st
from tradingbot import flurry_study as fl

def med(x):
    return f"{st.median(x):6.1f}" if x else "     -"

for f in sorted(glob.glob("deepdip/flows/flows-*.jsonl")):
    rows = [json.loads(l) for l in open(f)]
    ntx, d = [], {"pre10": [], "post3": [], "post20": [], "txN": [], "sellpct": [], "edge_s": [], "flat3": 0}
    for r in rows:
        txs = r["rec"]["txs"]
        ntx.append(len(txs))
        flow = fl.slot_flow(r["rec"])
        if not flow:
            continue
        sl = flow["slots"]
        traded = [s["slot"] for s in sl if s["n_buys"] + s["n_sells"]]
        for i in range(1, len(sl)):
            p0, p1 = sl[i - 1]["price"], sl[i]["price"]
            if not (p0 and p1) or not (0.7 < p1 / p0 <= 0.8) or (sl[i]["sol"] or 0) < 20:
                continue
            n = sl[i]["slot"]
            post3 = sum(1 for x in traded if n < x <= n + 3)
            d["pre10"].append(sum(1 for x in traded if n - 10 <= x < n))
            d["post3"].append(post3)
            d["post20"].append(sum(1 for x in traded if n < x <= n + 20))
            d["flat3"] += post3 == 0
            inN = [t for t in txs if t[1] == n]
            d["txN"].append(len(inN))
            sells = [-t[4] for t in inN if t[4] < 0 and t[3] > 0]
            sol_before = sl[i - 1]["sol"] or 0
            if sells and sol_before:
                d["sellpct"].append(100 * max(sells) / sol_before)
            tN = inN[0][0] if inN else None
            if tN is not None:
                ws = [w for w in r.get("windows", []) if w[0] - r["create_ts"] <= tN <= w[1] - r["create_ts"]]
                if ws:
                    d["edge_s"].append(min(tN - (ws[0][0] - r["create_ts"]), (ws[0][1] - r["create_ts"]) - tN))
    nd = len(d["post3"])
    print(f"{f.split('/')[-1]}: {len(rows)} pools, txs/pool med {med(ntx)}, dips {nd}, flat N+1..N+3 "
          f"{(100*d['flat3']/nd if nd else 0):.0f}%")
    print(f"   medians: traded slots pre10 {med(d['pre10'])} | post3 {med(d['post3'])} | post20 {med(d['post20'])}"
          f" | txs in N {med(d['txN'])} | biggest sell in N % of SOL {med(d['sellpct'])} | s to window edge {med(d['edge_s'])}")
