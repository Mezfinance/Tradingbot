"""Retail-inflow entry, free preview on watch.db (12-05, Jerome: "watch for retail money coming in; once it has come
in and it hasn't been rugged within a period, we enter and hold for our 6 minutes"). Read only, no API.

Exception to the 3-slot rule for THIS idea only (Jerome). Observational, untouched pools: hypothesis only.

Data (all in watch.db):
  * trigger  = watch_flurry (flows-cache, per-tx payers, first ~180 s). Retail = one-off payers (<= 2 txs in the
    pool, <= 2 pools in the cache), as in counterparty.py. Read at --trig-s seconds (Jerome 12-05: "if retail comes
    into a pool at > $25 for a period, then it's safe to jump into"): >= 1/3/5 retail buys of >= $25 each; a $25+
    retail buy in every 30 s bucket of the last 60/90/120 s (sustained); retail net buy >= $25/100/250/500
    cumulative; and pools with NO $25+ retail buy. USD from watch_market SOL price nearest pool creation.
  * rugs     = watch_launch_live.pulled_ts (LP pull time vs create_ts). Pull before entry = no entry (the wait).
    Pull inside the hold, or pool SOL at exit <= 50% of entry SOL, = -100% (rug guard).
  * returns  = watch_launch_path reserves at fixed seconds after creation (same units at entry and exit): entry at
    E in --entries (180, 240), exit at X in --exits (360, 600). Holds: 180->360 3 min, 240->360 2 min,
    180->600 7 min, 240->600 6 min. Sized fills on constant product: buy f of pool SOL at E, sell those tokens at X,
    minus --cost-pct round trip (1%). f in 0 (mid), 0.2, 0.5, 1 %.
Control rows: every flurry pool alive at E with the same entry / exit, with no trigger. A trigger only matters if it
beats its control. Rug-rate rows use every flurry pool with a scorer row (pulled_ts covers ~1,468 pools), returns only
those with launch_path points (~215), so n is small: this decides whether a Helius fetch is worth it, nothing more.

    python retail_preview.py --db /data/watch.db > retail_preview.out
"""
import argparse
import json
import sqlite3
from collections import defaultdict


def med(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else 0.0


def stat(xs):
    if not xs:
        return "n   0"
    return (f"n {len(xs):3d}  mean {100*sum(xs)/len(xs):+7.1f}%  median {100*med(xs):+6.1f}%  "
            f"win {100*sum(x > 0 for x in xs)/len(xs):3.0f}%  rug {100*sum(x <= -0.999 for x in xs)/len(xs):3.0f}%")


def load(c):
    flurry = {}
    for p, d in c.execute("SELECT pool, data FROM watch_flurry"):
        try:
            r = json.loads(d)
        except Exception:
            continue
        rec = r.get("rec") or r
        txs = rec.get("txs") or []
        if txs and not str(r.get("token_mint") or "").endswith("pump"):
            flurry[p] = txs
    live = {p: (ct, pt) for p, ct, pt in c.execute("SELECT pool, create_ts, pulled_ts FROM watch_launch_live "
                                                   "WHERE create_ts IS NOT NULL")}
    path = defaultdict(dict)
    for p, s, sol, tok in c.execute("SELECT pool, sec, sol, tok FROM watch_launch_path"):
        if sol and tok:
            path[p][int(s)] = (float(sol), float(tok))
    return flurry, live, path


def retail_buys(flurry, trig_s):
    """pool -> (retail net buy SOL by trig_s, [(t, sol) of each retail BUY by trig_s])."""
    pools_of = defaultdict(set)
    for pool, txs in flurry.items():
        for t in txs:
            if len(t) > 4 and t[2]:
                pools_of[t[2]].add(pool)
    out = {}
    for pool, txs in flurry.items():
        n = defaultdict(int)
        for t in txs:
            if len(t) > 4 and t[2]:
                n[t[2]] += 1
        net, buys = 0.0, []
        for t in txs:
            if len(t) < 5 or not t[2] or t[4] is None or t[0] is None or t[0] > trig_s:
                continue
            if n[t[2]] <= 2 and len(pools_of[t[2]]) <= 2:
                net += t[4]
                if t[4] > 0:
                    buys.append((t[0], t[4]))
        out[pool] = (net, buys)
    return out


def sustained(buys, min_sol, end_s, period_s, bucket_s=30):
    """A retail buy >= min_sol in every bucket_s bucket of the last period_s before end_s."""
    k = int(period_s // bucket_s)
    for i in range(k):
        lo, hi = end_s - (i + 1) * bucket_s, end_s - i * bucket_s
        if not any(lo < t <= hi and s >= min_sol for t, s in buys):
            return False
    return True


def trade(path, e, x, f, cost, pulled_rel):
    """Return of buying f of pool SOL at second e and selling at second x; None if a needed point is missing."""
    if pulled_rel is not None and e < pulled_rel <= x:
        return -1.0
    if e not in path or x not in path:
        return None
    se, te = path[e]
    sx, tx = path[x]
    if sx <= 0.5 * se:
        return -1.0
    if f == 0:
        return (sx / tx) / (se / te) - 1 - cost
    b = f * se
    tok = te * b / (se + b)
    out = sx * tok / (tx + tok)
    return out / b - 1 - cost


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--trig-s", type=float, default=120, help="retail flow counted up to this second")
    ap.add_argument("--usd", default="25,100,250,500", help="retail cumulative net buy thresholds, USD")
    ap.add_argument("--trade-usd", type=float, default=25, help="Jerome's per-trade retail size, USD")
    ap.add_argument("--sol-usd", type=float, default=0, help="fixed SOL price; 0 = watch_market nearest pool creation")
    ap.add_argument("--entries", default="180,240")
    ap.add_argument("--exits", default="360,600")
    ap.add_argument("--cost-pct", type=float, default=1.0)
    a = ap.parse_args()
    c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    flurry, live, path = load(c)
    sig = retail_buys(flurry, a.trig_s)
    cost = a.cost_pct / 100
    usds = [float(v) for v in a.usd.split(",")]
    mk = sorted((ts, v) for ts, v in c.execute("SELECT ts, sol_usd FROM watch_market WHERE sol_usd > 0")) \
        if not a.sol_usd else []
    import bisect
    def sol_usd(ts):
        if a.sol_usd or not mk:
            return a.sol_usd or 150.0
        i = min(bisect.bisect_left(mk, (ts,)), len(mk) - 1)
        return mk[i][1]
    entries = [int(v) for v in a.entries.split(",")]
    exits = [int(v) for v in a.exits.split(",")]
    pools = [p for p in flurry if p in live]
    rel = {p: (live[p][1] - live[p][0]) if live[p][1] else None for p in pools}
    px = {p: sol_usd(live[p][0]) for p in pools}
    big = {p: [(t, v) for t, v in sig[p][1] if v * px[p] >= a.trade_usd] for p in pools}
    order = sorted(pools, key=lambda p: live[p][0])
    half = {p: ("A" if i < len(order) / 2 else "B") for i, p in enumerate(order)}
    nets = sorted(sig[p][0] for p in pools)
    print(f"flurry pools {len(flurry)}; with scorer row (create/pull times) {len(pools)}; with launch_path points "
          f"{sum(p in path for p in pools)}; SOL/USD median {med(list(px.values())):.0f}; "
          f"retail net buy SOL by {a.trig_s:.0f} s: median {med(nets):+.2f}, "
          f"p75 {nets[3*len(nets)//4] if nets else 0:+.2f}, p90 {nets[9*len(nets)//10] if nets else 0:+.2f}")

    T = a.trig_s
    tu = a.trade_usd
    triggers = []
    for k in (1, 3, 5):
        triggers.append((f">= {k} retail buys >= ${tu:g}", (lambda p, k=k: len(big[p]) >= k)))
    triggers.append((f"NO retail buy >= ${tu:g}", lambda p: not big[p]))
    for per in (60, 90, 120):
        if per <= T:
            triggers.append((f"${tu:g}+ retail every 30s, {per}s",
                             (lambda p, per=per: sustained(big[p], 0, T, per))))
    for u in usds:
        triggers.append((f"retail net >= ${u:g}", (lambda p, u=u: sig[p][0] * px[p] >= u)))
    triggers.append(("CONTROL (all pools)", lambda p: True))

    # HEADLINE: is "retail $25+ for a period" safe? 6-min LP-pull rate after entry at 180 s vs pools without it
    def pull6(group, e=180, h=360):
        ent = [p for p in group if rel[p] is None or rel[p] > e]
        k = sum(1 for p in ent if rel[p] is not None and e < rel[p] <= e + h)
        return k, len(ent)
    ck, cn = pull6(pools)
    ctrl = ck / max(cn, 1)
    print(f"\nHEADLINE (Jerome's thesis: retail >= ${tu:g} buys for a period => safe to enter). Share of entered pools "
          f"whose LP is pulled within 6 min of entry at 180 s.\n  all pools: {100*ctrl:.1f}% (n {cn}). "
          f"PASS = n >= 30 and the trigger's rate is at most HALF of both the pools without it and all pools.")
    print(f"  {'trigger':32} {'with':>6}  {'n':>5}   {'without':>7}  {'n':>5}   verdict")
    for name, fn in triggers:
        if name.startswith("CONTROL"):
            continue
        k, n = pull6([p for p in pools if fn(p)])
        k2, n2 = pull6([p for p in pools if not fn(p)])
        r, r2 = k / max(n, 1), k2 / max(n2, 1)
        verdict = "too few" if n < 30 or n2 < 10 else ("PASS" if r <= 0.5 * r2 and r <= 0.5 * ctrl else "FAIL")
        print(f"  {name:32} {100*r:5.1f}%  {n:5d}   {100*r2:6.1f}%  {n2:5d}   {verdict}")
    print("  (LP pulls only; slow drains / dev dumps show up as -100% via the 50% SOL guard in the returns below)")
    print(f"\ntrigger read at {T:.0f} s after creation (flows-cache ends ~180 s); entry at each E below")
    print("\nRUG RATE (pulled_ts, all pools with a scorer row). Entered = not pulled by entry; rug = pulled in the hold.")
    print("  trigger                          entry  pools fired  entered   pulled by +1m  +3m   +6m   +10m")
    for name, fn in triggers:
        for e in entries:
            fired = [p for p in pools if fn(p)]
            ent = [p for p in fired if rel[p] is None or rel[p] > e]
            row = []
            for h in (60, 180, 360, 600):
                k = sum(1 for p in ent if rel[p] is not None and e < rel[p] <= e + h)
                row.append(f"{100*k/max(len(ent),1):4.0f}%")
            print(f"  {name:32} {e:5d}  {len(fired):11d}  {len(ent):7d}   " + "  ".join(row))

    print(f"\nRETURNS (launch_path pools only; net of {a.cost_pct:g}% round trip; rug = pull in hold or SOL <= 50%)")
    for e in entries:
        for x in exits:
            if x <= e:
                continue
            print(f"\n hold {e}s -> {x}s ({(x-e)/60:.0f} min)")
            for name, fn in triggers:
                for f in (0.0, 0.002, 0.005, 0.01):
                    rs, ha = [], {"A": [], "B": []}
                    for p in pools:
                        if not fn(p) or (rel[p] is not None and rel[p] <= e):
                            continue
                        r = trade(path.get(p, {}), e, x, f, cost, rel[p])
                        if r is None:
                            continue
                        rs.append(r)
                        ha[half[p]].append(r)
                    lab = "mid " if f == 0 else f"{100*f:.1f}%"
                    print(f"   {name:32} {lab:5} {stat(rs)}   | A {100*med(ha['A']):+6.1f}%  B {100*med(ha['B']):+6.1f}% (medians)")


if __name__ == "__main__":
    main()
