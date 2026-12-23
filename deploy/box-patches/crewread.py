#!/usr/bin/env python3
"""Bundle tester (grad_arm GRAD_CREW) paper read: paper_v 2 rows only, under one top10 cut, since a start time.

Read-only, stdlib, no RPC. Joins each garm_crew_paper row (paper_v 2) to its garm_crew decision row (same curve)
for the decision time, rts / top10 and the top10 cut in force. Counts filled vs refused (paper_refused, by reason),
then on the filled trades: win rate, mean, median, total SOL, mean without the best trade, a 90% bootstrap range
on the mean, worst trades, every trade on a line. Armed tester trades (garm_trade crew) are listed apart.

Paper P&L = 0.5 SOL in at the entry pool state, out at the 300 s read, pool fee only. A live trade also pays
priority fees, the Sender tip on the buy and Jito + Sender tips on the sell (~0.003-0.004 SOL): --fixed charges that
per trade in the 'after fixed' lines.

  ~/sv/bin/python crewread.py [--rows /root/ls/prev2/grad-ride.jsonl] [--since 2026-12-22T13:23] [--top10-cut 0.35]
"""
import argparse
import datetime as dt
import json
import random
import statistics as stx


def read_rows(paths):
    for p in paths:
        try:
            f = open(p, "rb")
        except OSError as e:
            print("cannot read %s: %s" % (p, e))
            continue
        with f:
            for ln in f:
                try:
                    r = json.loads(ln)
                except Exception:   # noqa: BLE001  (partial last line while the sniper writes)
                    continue
                if isinstance(r, dict):
                    yield r


def ts(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%m-%d %H:%M") if t else "-"


def boot90(xs, n=5000, seed=7):
    if len(xs) < 2:
        return None, None
    rnd = random.Random(seed)
    k = len(xs)
    ms = sorted(sum(rnd.choice(xs) for _ in range(k)) / k for _ in range(n))
    return ms[int(0.05 * n)], ms[int(0.95 * n) - 1]


def summary(lab, pcts, size, fixed):
    if not pcts:
        print("  %-30s n 0" % lab)
        return
    n = len(pcts)
    lo, hi = boot90(pcts)
    ex = sorted(pcts)[:-1]
    sol = sum(size * p / 100.0 for p in pcts)
    print("  %-30s n %3d  win %3.0f%%  mean %+6.2f%%  median %+6.2f%%  90%% [%s, %s]  ex-best %s  total %+.4f SOL"
          "  after fixed %+.4f SOL" % (
              lab, n, 100.0 * sum(p > 0 for p in pcts) / n, stx.mean(pcts), stx.median(pcts),
              "%+.2f" % lo if lo is not None else "-", "%+.2f" % hi if hi is not None else "-",
              ("%+.2f%%" % stx.mean(ex)) if ex else "-", sol, sol - fixed * n))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", action="append", default=None, help="grad_arm rows (repeatable)")
    ap.add_argument("--since", default="2026-12-22T13:23", help="UTC start (decision time)")
    ap.add_argument("--top10-cut", type=float, default=0.35, help="only decisions made under this GRAD_CREW_MAX_TOP10"
                    " (0 = any)")
    ap.add_argument("--size", type=float, default=0.5)
    ap.add_argument("--fixed", type=float, default=0.004, help="SOL per live trade beyond the pool fee")
    a = ap.parse_args(argv)
    paths = a.rows or ["/root/ls/prev2/grad-ride.jsonl"]
    since = dt.datetime.strptime(a.since, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc).timestamp()

    decs, papers, armed = {}, {}, []
    for r in read_rows(paths):
        k, c = r.get("kind"), r.get("curve")
        if not c:
            continue
        if k == "garm_crew":
            decs.setdefault(c, r)
        elif k == "garm_crew_paper" and r.get("paper_v") == 2:
            papers.setdefault(c, r)
        elif k == "garm_trade" and r.get("crew"):
            armed.append(r)

    def keep(d):
        if not d or (d.get("t") or 0) < since:
            return False
        if a.top10_cut > 0:
            cut = d.get("crew_top10_cut")
            return cut is not None and abs(float(cut) - a.top10_cut) < 1e-9
        return True

    sel_decs = [d for d in decs.values() if keep(d)]
    matched = [d for d in sel_decs if d.get("match")]
    gate_ok = [d for d in matched if (d.get("skip") or "").startswith("dry")]
    print("== bundle tester paper (paper_v 2), decisions since %s UTC, top10 cut %s; rows from %s" % (
        a.since, a.top10_cut or "any", ", ".join(paths)))
    print("   shred migrations %d | bundled matches %d | passed every gate (paper or buy) %d" % (
        len(sel_decs), len(matched), len(gate_ok)))
    why = {}
    for d in matched:
        s = d.get("skip") or "BUY (armed)"
        s = s.split(":")[0].split("(")[0].strip()
        if s[:3] in ("rts", "top"):
            s = s.split()[0] + (" unknown" if "unknown" in (d.get("skip") or "") else " over cut")
        why[s] = why.get(s, 0) + 1
    for s, n in sorted(why.items(), key=lambda kv: -kv[1]):
        print("     %4d  %s" % (n, s))

    filled, refused, other = [], [], []
    for d in sorted(gate_ok, key=lambda d: d.get("t") or 0):
        p = papers.get(d["curve"])
        if p is None:
            other.append((d, "no paper row yet (open, or written before paper_v 2)"))
        elif p.get("paper_refused"):
            refused.append((d, p))
        elif p.get("paper_pct") is None:
            other.append((d, "paper error: %s" % (p.get("error") or "no pct")))
        else:
            filled.append((d, p))
    print("\n   filled %d | refused %d | no result %d" % (len(filled), len(refused), len(other)))
    rw = {}
    for _, p in refused:
        s = p["paper_refused"].split(":")[0].split("(")[0].strip()
        rw[s] = rw.get(s, 0) + 1
    for s, n in sorted(rw.items(), key=lambda kv: -kv[1]):
        print("     refused %4d  %s" % (n, s))
    for d, s in other:
        print("     no result  %s %s  %s" % (ts(d.get("t")), (d.get("mint") or "")[:8], s))

    pcts = [float(p["paper_pct"]) for _, p in filled]
    print("\n== FILLED PAPER TRADES (%g SOL, 300 s hold, pool fee only; fixed %.4f SOL/trade in 'after fixed')" % (
        a.size, a.fixed))
    summary("all filled", pcts, a.size, a.fixed)
    h = len(pcts) // 2
    if h >= 2:
        summary("first half (time)", pcts[:h], a.size, a.fixed)
        summary("second half (time)", pcts[h:], a.size, a.fixed)
    if filled:
        worst = sorted(filled, key=lambda dp: float(dp[1]["paper_pct"]))[:5]
        print("  worst: " + ", ".join("%s %+.1f%%" % ((p.get("mint") or "")[:8], float(p["paper_pct"]))
                                      for _, p in worst))
    print("\n  %-11s %-8s %8s %9s  %5s %5s  %4s %6s  %7s %5s  %s" % (
        "UTC", "mint", "pct", "SOL", "rts", "top10", "buys", "bSOL", "poolin", "entlg", "exit"))
    for d, p in filled:
        pct = float(p["paper_pct"])
        print("  %-11s %-8s %+7.1f%% %+9.4f  %5s %5s  %4s %6.2f  %+7.2f %5s  %s" % (
            ts(d.get("t")), (p.get("mint") or "")[:8], pct, a.size * pct / 100.0,
            "%.2f" % d["rts"] if d.get("rts") is not None else "-",
            "%.2f" % d["top10"] if d.get("top10") is not None else "-", d.get("buys_in_slot", "-"),
            d.get("buy_sol_in_slot") or 0.0, p.get("pool_in_sol") or 0.0, p.get("entry_slots_after_mig", "-"),
            p.get("exit", "-")))
    if refused:
        print("\n  refused (would_pct = what paper would have booked):")
        for d, p in refused:
            print("  %-11s %-8s would %s  %s" % (ts(d.get("t")), (p.get("mint") or "")[:8],
                                                ("%+.1f%%" % p["would_pct"]) if p.get("would_pct") is not None
                                                else "-", p["paper_refused"][:90]))
    arm = [r for r in armed if (r.get("t") or 0) >= since]
    print("\n== ARMED tester trades since %s UTC: %d" % (a.since, len(arm)))
    for r in arm:
        print("  %-11s %-8s net %s SOL  exit %s  landed +%s slots  tokens %s" % (
            ts(r.get("t")), (r.get("mint") or "")[:8],
            ("%+.4f" % r["true_net_sol"]) if r.get("true_net_sol") is not None else "-", r.get("exit"),
            r.get("land_slots_after_mig"), r.get("tokens")))


if __name__ == "__main__":
    main()
