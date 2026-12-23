#!/usr/bin/env python3
"""Live ride trades split by top1 (12-23, Jerome: 'check the backtest and live trades for a top1 rule'; a coin with
top1 49% / top10 50% sat just under the live top10 < 0.5 cut).

READ-ONLY, no RPC: reads grad-ride.jsonl in the sniper dir. top1 / top10 on the rows = the sniper's grad_rts figure
at the ride trigger (largest wallet's net CURVE tokens / 1e9 supply, creator included, wallet-to-wallet transfers not
seen, the curve itself is not a trader) = the same definition as gradfilter `top1`. Rows before 12-20 have no top1.

Prints:
  1. every landed ride trade (bag held): time, mint, top1, top10, rts, rem SOL, exit, true net SOL / % of cost, and
     the exit settings it ran under (hold / SL / from / trail / TP), oldest first;
  2. the trades with top1 known split by top1 >= X for each X (n, mean %, median %, win, SOL), per settings group
     and all together (settings changed over time: the pooled line is NOT one strategy);
  3. ride TRIGGERS (fired or skipped) by top1, so you see how often a top1 rule would bite live.

usage: gradtop1.py [grad-ride.jsonl] [--since 2026-12-20T00:00] [--cuts 0.05,0.10,0.15,0.20,0.25,0.30,0.40]
"""
import json
import os
import statistics
import sys
import time
from collections import Counter, defaultdict


def opt(a, name, default):
    return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else default


def load(path):
    rows = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    return rows


def f3(x):
    return "  ?  " if x is None else "%.3f" % x


def settings(r):
    tp = r.get("tp") if isinstance(r.get("tp"), dict) else {}
    g = lambda k: tp.get(k)
    return "hold %s SL %s from %s trail %s TP %s" % (r.get("hold_s"), g("sl_pct"), g("sl_delay_s"), g("trail_pct"),
                                                     g("tp_pct"))


def pct(r):
    tp = r.get("tp") if isinstance(r.get("tp"), dict) else {}
    cost = tp.get("cost_sol") or ((r.get("cost_lam") or 0) / 1e9) or None
    net = r.get("true_net_sol")
    if net is None or not cost:
        return None
    return net / cost * 100


def summ(rr, label):
    x = [p for p in (pct(r) for r in rr) if p is not None]
    sol = sum(r.get("true_net_sol") or 0 for r in rr)
    if not x:
        return "   %-26s n %3d  SOL %+.4f" % (label, len(rr), sol)
    return "   %-26s n %3d  mean %+6.1f%%  med %+6.1f%%  win %3.0f%%  SOL %+.4f  worst %+6.1f%%" % (
        label, len(rr), statistics.mean(x), statistics.median(x), 100 * sum(1 for v in x if v > 0) / len(x), sol, min(x))


def main(argv):
    a = argv[1:]
    path = a[0] if a and not a[0].startswith("--") else "/root/ls/prev2/grad-ride.jsonl"
    since = opt(a, "--since", "")
    t_lo = time.mktime(time.strptime(since, "%Y-%m-%dT%H:%M")) - time.timezone if since else 0
    cuts = [float(x) for x in opt(a, "--cuts", "0.05,0.10,0.15,0.20,0.25,0.30,0.40").split(",") if x.strip()]
    if not os.path.exists(path):
        print("missing", path)
        return 1
    rows = [r for r in load(path) if (r.get("t") or 0) >= t_lo]
    trades = [r for r in rows if r.get("kind") == "garm_trade" and r.get("ride") and not r.get("crew")]
    landed = [r for r in trades if r.get("tokens") and not r.get("landed_err")]
    landed.sort(key=lambda r: r.get("t") or 0)
    print("RIDE TRADES with a bag: %d (of %d ride trade rows); top1 known on %d. File %s%s" % (
        len(landed), len(trades), sum(1 for r in landed if r.get("top1") is not None), path,
        (" since %s UTC" % since) if since else ""))
    print("  time UTC     mint      top1   top10  rts    rem   exit                 net SOL    net %    settings")
    for r in landed:
        p = pct(r)
        print("  %s  %-8s  %s  %s  %s  %5s  %-20s %+8.4f  %s  %s" % (
            time.strftime("%m-%d %H:%M", time.gmtime(r.get("t") or 0)), (r.get("mint") or "")[:8], f3(r.get("top1")),
            f3(r.get("top10")), f3(r.get("rts")), "%.2f" % r["rem_sol"] if r.get("rem_sol") is not None else "?",
            str(r.get("exit"))[:20], r.get("true_net_sol") or 0.0, "%+6.1f%%" % p if p is not None else "   ?  ",
            settings(r)))
    known = [r for r in landed if r.get("top1") is not None]
    groups = defaultdict(list)
    for r in known:
        groups[settings(r)].append(r)
    print("\nSPLIT BY top1 (trades with top1 known). Per settings group first; the ALL block pools different exits "
          "and caps, so read it as a count, not as one strategy.")
    blocks = [(k, v) for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))] + [("ALL (pooled)", known)]
    for k, rr in blocks:
        print("  == %s: %d trades" % (k, len(rr)))
        print(summ(rr, "all"))
        for X in cuts:
            hi = [r for r in rr if r["top1"] >= X]
            if not hi:
                continue
            print(summ([r for r in rr if r["top1"] < X], "top1 < %.2f (kept)" % X))
            print(summ(hi, "top1 >= %.2f (would skip)" % X))
    trig = [r for r in rows if (r.get("mode") == "ride" or r.get("ride")) and r.get("top1") is not None
            and not r.get("crew")]
    print("\nRIDE TRIGGER ROWS with top1 (fired or skipped): %d" % len(trig))
    for X in cuts:
        hi = [r for r in trig if r["top1"] >= X]
        why = Counter((r.get("skip") or ("FIRED" if r.get("kind") == "garm_trade" else "other"))[:40] for r in hi)
        print("   top1 >= %.2f: %4d  (%s)" % (X, len(hi), ", ".join("%s %d" % kv for kv in why.most_common(4))))
    corner = [r for r in trig if r["top1"] >= 0.25 and r.get("top10") is not None and r["top10"] < 0.5]
    print("   top1 >= 0.25 with top10 < 0.50 (the corner): %d triggers, %d of them traded" % (
        len(corner), sum(1 for r in corner if r.get("kind") == "garm_trade")))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
