#!/usr/bin/env python3
"""01-02 read-only: past bundle-trader decisions (garm_crew rows, bundled match) whose every gate miss is within
--margin % of its cut (rts > cut up to cut x 1.1, top10 >= cut up to cut x 1.1, top1 > cut up to cut x 1.1), i.e.
the coins the coin flip (grad_arm GRAD_CREW_FLIP_PCT) would have flipped. Cuts come from each row (crew_*_cut).
No RPC, no credits. Usage: python3 crewflip.py [grad-ride.jsonl] [--margin 10] [--since 2026-12-27]"""
import json
import sys
import time


def main(argv):
    path, margin, since = "grad-ride.jsonl", 10.0, None
    a = list(argv)
    while a:
        x = a.pop(0)
        if x == "--margin":
            margin = float(a.pop(0))
        elif x == "--since":
            since = time.mktime(time.strptime(a.pop(0), "%Y-%m-%d")) - time.timezone
        else:
            path = x
    rows = []
    for ln in open(path, errors="ignore"):
        if '"garm_crew"' not in ln:
            continue
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if r.get("kind") != "garm_crew" or not r.get("match"):
            continue
        if since and (r.get("t") or 0) < since:
            continue
        rows.append(r)
    f = 1 + margin / 100.0
    inside, border, out, unknown = [], [], 0, 0
    for r in rows:
        gates = [("rts", r.get("crew_rts_cut"), ">"), ("top10", r.get("crew_top10_cut"), ">="),
                 ("top1", r.get("crew_top1_cut"), ">")]
        miss, bad, unk = [], False, False
        for name, cut, op in gates:
            if not cut:
                continue
            v = r.get(name)
            if v is None:
                unk = True
                break
            if (v > cut) if op == ">" else (v >= cut):
                miss.append("%s %.3f vs %.3f" % (name, v, cut))
                if v > cut * f + 1e-12:
                    bad = True
        if unk:
            unknown += 1
        elif not miss:
            inside.append(r)
        elif bad:
            out += 1
        else:
            border.append((r, miss))
    print("bundled match decisions: %d | inside every cut %d | BORDERLINE (within %g%%) %d | past borderline %d | "
          "unknown value %d" % (len(rows), len(inside), margin, len(border), out, unknown))
    print("\nBORDERLINE (would be flipped):")
    print("%-19s %-44s %-44s %-10s %-6s %-6s %-6s  %s" % ("time UTC", "mint", "pool", "slot", "rts", "top10", "top1",
                                                        "misses | decision"))
    for r, miss in border:
        print("%-19s %-44s %-44s %-10s %-6s %-6s %-6s  %s | %s" % (
            time.strftime("%m-%d %H:%M:%S", time.gmtime(r.get("t") or 0)), r.get("mint"), r.get("pool"),
            r.get("slot"), r.get("rts"), r.get("top10"), r.get("top1"), "; ".join(miss),
            (r.get("skip") or "BUY")[:60]))


if __name__ == "__main__":
    main(sys.argv[1:])
