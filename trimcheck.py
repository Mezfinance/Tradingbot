#!/usr/bin/env python3
"""Trim a merged capture to the captured window AND check the real Helius trade sizes came through.

Usage: python trimcheck.py ourflows-C.jsonl ourflows-C-win.jsonl
Trim: keep each pool's rows between its first and last captured slot (as for ourflows-AB-win).
Sizes: the merge (12-01 code on) stores rec['amt'] = {slot: [buy_sol, sell_sol, max_buy]} from the Helius txs.
Our own capture rows keep +-1e-9 placeholders; real sizes live only in 'amt'. A merge from older code has no 'amt'.
"""
import json, statistics, sys

src, dst = sys.argv[1], sys.argv[2]
n = k = with_amt = slots_ours = slots_sized = 0
buys = []
with open(dst, "w") as out, open(src) as f:
    for line in f:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        n += 1
        rec = r.get("rec") or {}
        txs = rec.get("txs") or []
        ours = sorted({t[1] for t in txs if t[3] != 0.0})
        if not ours:
            continue
        lo, hi = ours[0], ours[-1]
        rec["txs"] = [t for t in txs if lo <= t[1] <= hi]
        amt = rec.get("amt") or {}
        if amt:
            with_amt += 1
        for s in ours:
            slots_ours += 1
            a = amt.get(str(s))
            if a and (a[0] > 1e-6 or a[1] > 1e-6):
                slots_sized += 1
                if a[0] > 1e-6:
                    buys.append(a[0])
        out.write(json.dumps(r) + "\n")
        k += 1
print(f"pools in {n}, written {k} -> {dst}")
print(f"pools with real sizes (rec['amt']): {with_amt}/{n}" + ("   <-- NONE: the merge ran on old code, fly deploy and re-merge" if n and not with_amt else ""))
print(f"captured slots with a Helius size: {slots_sized}/{slots_ours} ({100.0 * slots_sized / max(slots_ours, 1):.0f}%)")
if buys:
    q = statistics.quantiles(buys, n=10) if len(buys) > 1 else [buys[0]]
    print(f"buy SOL per slot: median {statistics.median(buys):.3f}, p10 {q[0]:.3f}, p90 {q[-1]:.3f} (n={len(buys)})")
