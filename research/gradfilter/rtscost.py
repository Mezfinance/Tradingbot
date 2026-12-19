#!/usr/bin/env python3
"""12-19: credit cost of the live round_trip_share history (tradingbot/grad_rts.py) per curve and per day, from the
gradfilter fetch (pools.jsonl: curve_pages = pages of 100 txs from creation to the migration, 10 credits each =
the same Helius price as the live load, 10 credits per 100 full txs). Free, no RPC.

    python3 -u rtscost.py --dir D [--cap 1.5] [--rts 0.30] [--hold 30] [--sl 15] [--rate 340]

Per START (load begins when the curve first has <= START SOL left) x per-curve credit CAP (the live init counts the curve's txs first
with signatures calls, 10 credits per 1,000, and doesn't load a curve over the cap: 'rts unknown' -> skip): curves loaded per day, credits per day, and what it costs in trades:
the study's trade set (COMPLETE ride at --cap, no-big class, rts <= --rts) split into kept / lost to the cap / lost
because the load would not be ready in time (load seconds = credits / --rate, measured 12-19 on H7Y2: 10,280 credits
in 30 s; vs the seconds from <= START to <= cap). Tail credits = one 10-credit read per 3 s while a trade happens
between START and completion. Limits: only curves that really migrated are in the file (curves that reach START
and stall are not), and the history to our buy is taken as the history to the migration (slightly high).
"""
from __future__ import annotations

import argparse
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gradfilter as gf  # noqa: E402

if not hasattr(gf, "window_rows"):
    # box: the running fetch keeps the old gradfilter.py; the newer copy sits
    # beside it as gradfilter.new
    import importlib.machinery as _im
    import importlib.util as _iu
    _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gradfilter.new")
    if not os.path.exists(_p):
        sys.exit("rtscost: gradfilter.py has no window_rows and no gradfilter.new beside it")
    _ld = _im.SourceFileLoader("gradfilter_new", _p)
    _sp = _iu.spec_from_loader("gradfilter_new", _ld)
    gf = _iu.module_from_spec(_sp)
    _ld.exec_module(gf)


def first_at(tr, X):
    return next((r for r in tr if gf.REAL_END - gf.real_sol_from_ata(r[5]) <= X), None)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="gradfilter")
    ap.add_argument("--cap", type=float, default=1.5)
    ap.add_argument("--rts", type=float, default=0.30)
    ap.add_argument("--hold", type=int, default=30)
    ap.add_argument("--sl", type=float, default=15.0)
    ap.add_argument("--fee-bps", type=float, default=125.0)
    ap.add_argument("--fixed", type=float, default=0.004)
    ap.add_argument("--big-sol", type=float, default=5.0)
    ap.add_argument("--rate", type=float, default=340.0, help="credits loaded per second (H7Y2: 10,280 in 30 s)")
    ap.add_argument("--starts", default="10,5,3,2.5")
    ap.add_argument("--caps", default="1000,3000,6000,12000,25000,0", help="per-curve credit caps, 0 = none")
    a = ap.parse_args(argv)
    ga = types.SimpleNamespace(fee_bps=a.fee_bps, hold=a.hold, sl=a.sl, fixed=a.fixed, size=a.cap)
    raw = [p for p in gf.latest_rows(gf.read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values()
           if p.get("trades") and p.get("reached_start")]
    if not raw:
        print("no complete pools")
        return
    raw.sort(key=lambda p: p["mig_bt"])
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    cr = sorted(p["curve_pages"] * 10 for p in raw)
    q = lambda f: cr[min(len(cr) - 1, int(f * len(cr)))]  # noqa: E731
    print("RTS HISTORY COST from %d real migrations with full curve history over %.1f d (%.0f/day)" % (
        len(raw), days, len(raw) / days))
    print("  credits per curve (creation -> migration): median %d  p75 %d  p90 %d  p99 %d  max %d  mean %.0f" % (
        q(.5), q(.75), q(.9), q(.99), cr[-1], sum(cr) / len(cr)))
    print("  everything loaded, no cap: %.0f credits/day = %.1fM / 30 d\n" % (sum(cr) / days, sum(cr) / days * 30 / 1e6))
    rows, pcts = [], {}
    for p in raw:
        w = gf.window_rows(p, a.cap, ga)
        trade = None
        if w is not None and w[1][1]["big_c"] < a.big_sol:
            r = w[0].get("round_trip_share")
            if r is not None and r <= a.rts:
                trade = w[1][1]["ride_net"]
                pcts[id(p)] = w[1][1]["ride_pct"]
        rows.append((p, trade))
    nt = sum(1 for _, t in rows if t is not None)
    print("trade set: COMPLETE ride at <= %g SOL, hold %d s, SL %g%%, no-big, rts <= %.2f: %d trades (%.2f/day), "
          "%+.3f SOL total\n" % (a.cap, a.hold, a.sl, a.rts, nt, nt / days, sum(t for _, t in rows if t is not None)))
    # 12-19 (Jerome: 'busy curves, aren't they the ones we want?'): the trade set split by the curve's history size
    # (txs creation -> migration), credits at the LIVE price (a full page of 250 txs bills 30 credits = 12 per 100)
    # and load seconds at --rate. Shows what each per-curve cap gives up.
    print("BY HISTORY SIZE (whole curve history, live price 12 credits / 100 txs, load at %g credits/s):" % a.rate)
    print("%14s %7s %7s %8s %9s %10s %10s %9s" % ("txs", "curves", "trades", "mean %", "median %", "SOL total",
                                                  "credits", "load s"))
    edges = [0, 5000, 10000, 25000, 50000, 100000, 10 ** 12]
    for lo, hi in zip(edges, edges[1:]):
        grp = [(p, t) for p, t in rows if lo <= p["curve_pages"] * 100 < hi]
        if not grp:
            continue
        tt = [t for _, t in grp if t is not None]
        pct = sorted(pcts[id(p)] for p, t in grp if t is not None)
        crs = sorted(p["curve_pages"] * 100 * 0.12 for p, _ in grp)
        med_c = crs[len(crs) // 2]
        lab = "%dk-%s" % (lo // 1000, "%dk" % (hi // 1000) if hi < 10 ** 12 else "up")
        print("%14s %7d %7d %+8.1f %+9.1f %+10.3f %10.0f %9.1f" % (
            lab, len(grp), len(tt), sum(pct) / len(pct) if pct else 0, pct[len(pct) // 2] if pct else 0,
            sum(tt), med_c, med_c / a.rate))
    print("  credits / load s = median per curve in the band; trades = the set above (rts <= %.2f, no-big)\n" % a.rts)
    caps = [int(c) for c in a.caps.split(",")]
    print("%6s %7s %7s %10s %8s %9s %7s %8s %10s %8s %10s" % (
        "start", "cap", "/day", "credits/d", "M/30d", "tail/d", "capped", "kept", "kept SOL", "lost cap", "lost late"))
    for S in (float(x) for x in a.starts.split(",")):
        for C in caps:
            n = cred = tail = capped = kept = lost_c = lost_l = 0
            kept_sol = 0.0
            for p, t in rows:
                tr = p["trades"]
                r0 = first_at(tr, S)
                if r0 is None:
                    continue
                n += 1
                full = p["curve_pages"] * 12      # live price: 30 credits per 250-tx page
                frac = sum(1 for r in tr if r[0] <= r0[0]) / len(tr)     # history up to START (by trades)
                c = full * frac
                is_capped = C and c > C
                txs = c / 0.12                                          # full txs (12 credits per 100)
                if C:      # live init counts txs first: signatures calls of 1,000 at 10 credits each
                    cred += 10 * (int(min(txs, C * 10) // 1000) + 1) + (0 if is_capped else c)
                else:
                    cred += c
                capped += bool(is_capped)
                after = [r for r in tr if r[0] > r0[0]]
                tail += 10 * min(len(after), max(1, (p["mig_bt"] - r0[0]) / 3.0)) if after else 0
                if t is None:
                    continue
                r1 = first_at(tr, a.cap)
                if is_capped:
                    lost_c += 1
                elif r1 is not None and c / a.rate + 1.5 > r1[0] - r0[0] + 3.0:   # +3 s: WS push / trade spacing
                    lost_l += 1
                else:
                    kept += 1
                    kept_sol += t
            print("%6g %7s %7.0f %10.0f %8.2f %9.0f %6.0f%% %8d %+10.3f %8d %10d" % (
                S, C or "none", n / days, cred / days, (cred + tail) / days * 30 / 1e6, tail / days,
                capped / max(n, 1) * 100, kept, kept_sol, lost_c, lost_l))
    print("\n  M/30d = (history + tail) credits per 30 days. lost late = load not done before the curve reached the cap"
          " (rate %g credits/s); a lost trade means 'rts unknown' -> skip." % a.rate)


if __name__ == "__main__":
    main()
