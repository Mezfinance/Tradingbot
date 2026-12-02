#!/usr/bin/env python3
"""Rebuild the OLD merge (thin pools dropped) from an existing keep-all merge, with no Helius credits.

Old merge rule: drop a pool with < 6 captured slots or < 12 buy+sell events. The merged rows keep one row per
captured buy and one per captured sell (sizes +-1e-9), so the counts come straight back out of the merge.
Thinness is judged on the FULL merge (--full); the pools that pass are then copied from --flows (e.g. the
window-trimmed file) to --out.
Usage: python3 oldthin.py --full ourflows-AB.jsonl --flows ourflows-AB-win.jsonl --out ourflows-AB-old-win.jsonl
"""
import argparse, json

ap = argparse.ArgumentParser()
ap.add_argument("--full", required=True)
ap.add_argument("--flows", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--min-slots", type=int, default=6)
ap.add_argument("--min-swaps", type=int, default=12)
a = ap.parse_args()

keep, n = set(), 0
with open(a.full) as f:
    for line in f:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        n += 1
        slots, swaps = set(), 0
        for row in (r.get("rec") or {}).get("txs") or []:
            x = row[3]
            if x and abs(x) < 1e-6:          # our captured buy (-1e-9) or sell (+1e-9); anchors carry 0.0
                slots.add(row[1]); swaps += 1
        if len(slots) >= a.min_slots and swaps >= a.min_swaps:
            keep.add(r.get("pool"))
print(f"full merge: {n} pools, {len(keep)} pass the old thin filter ({n - len(keep)} thin dropped)")

kept = seen = 0
with open(a.flows) as f, open(a.out, "w") as o:
    for line in f:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        seen += 1
        if r.get("pool") in keep:
            o.write(line if line.endswith("\n") else line + "\n"); kept += 1
print(f"{a.flows}: {seen} pools -> {kept} written to {a.out}")
