#!/usr/bin/env python3
"""gradloadmiss.py (12-31, Jerome: 'double check that we're not skipping trades due to loading times').

Read-only, no RPC, no credits. Run in /root/ls/prev2:
    ~/sv/bin/python -u gradloadmiss.py [--since EPOCH] [--hours H]
Default window = since the running grad_arm started (else the last 48 h).

grad_arm's ride gate skips a curve whose rts / top10 / top1 is not known yet (history still loading, tail not caught
up, top-holder balances not read or too old). Those skips release the curve's key, so the next WS push gates it again.
A LOADING MISS is a curve that only ever got loading skips: it completed (or left the window) before any real answer.
Per ride curve (rows kind garm, mode ride) this prints:
  * every row's reason class: LOADING / CAPPED (history too big, intended) / OVER CUT / FIRED / MAX TRADES / BUSY /
    WALLET / OTHER, and the curve's outcome (first non-loading verdict, or LOADING MISS);
  * for loading rows: what was missing (rts history state, tail, balances), history start delay after the curve
    entered the watch window (rts_wait_start_s), history load time (rts_hist_s), txs, SOL left;
  * the completion time (gradlive grad-completions.jsonl, else the sniper's own garm_shred_mig row) and the seconds
    from the first trigger to completion = how long the gate had to get an answer;
  * for LOADING MISSES, the stale / partial figures known at the last row (rts_partial, top10_hist) so we can see
    whether the coin would probably have passed the gates anyway.
"""
import argparse
import json
import os
import subprocess
import time
from collections import Counter, defaultdict


def hms(t):
    return time.strftime("%m-%d %H:%M:%S", time.gmtime(t)) if t else "-"


def f3(x):
    return "%.3f" % x if isinstance(x, (int, float)) else str(x)


def klass(r):
    s = r.get("skip") or ""
    if not s:
        return "FIRED"
    if "unknown" in s:
        if r.get("rts_state") in ("capped", "budget") or "capped" in s or "budget" in s:
            return "CAPPED"
        return "LOADING"
    if s.startswith("max trades"):
        return "MAX TRADES"
    if s.startswith("max loss"):
        return "MAX LOSS"
    if s.startswith(("rts ", "top10 ", "top1 ")):
        return "OVER CUT"
    if s.startswith("busy"):
        return "BUSY"
    if s.startswith("wallet"):
        return "WALLET"
    return "OTHER"


def missing(r):
    s = r.get("skip") or ""
    return s.split(" ", 2)[0] + " " + s[s.find("("):][:48] if "(" in s else s[:50]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", type=float, default=None)
    ap.add_argument("--hours", type=float, default=None)
    ap.add_argument("--dir", default="/root/ls/prev2")
    a = ap.parse_args()
    os.chdir(a.dir)
    t0 = a.since
    if t0 is None and a.hours:
        t0 = time.time() - a.hours * 3600
    if t0 is None:
        pid = subprocess.getoutput("pgrep -f '[g]rad_arm.py run' | head -1").strip()
        up = int(subprocess.getoutput("ps -o etimes= -p " + pid).strip() or 0) if pid else 0
        t0 = time.time() - up if up else time.time() - 48 * 3600
    rows = defaultdict(list)
    mig = {}
    with open("grad-ride.jsonl", "rb") as f:
        for line in f:
            if b'"ride"' not in line and b"garm_shred_mig" not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if (r.get("t") or 0) < t0:
                continue
            if r.get("kind") == "garm_shred_mig":
                mig.setdefault(r.get("curve"), r.get("t"))
            elif r.get("kind") == "garm" and r.get("mode") == "ride":
                rows[r.get("curve")].append(r)
    comp = {}
    try:
        for line in open("grad-completions.jsonl", errors="ignore"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("kind") == "complete" and (r.get("t_complete") or 0) >= t0:
                comp.setdefault(r.get("curve"), r.get("t_complete"))
    except OSError:
        pass
    print("since %s UTC, now %s UTC: %d ride curves, %d trigger rows" % (
        hms(t0), hms(time.time()), len(rows), sum(len(v) for v in rows.values())))
    rc = Counter(klass(r) for v in rows.values() for r in v)
    print("rows by class: " + ", ".join("%s %d" % kv for kv in rc.most_common()))
    lc = Counter(missing(r) for v in rows.values() for r in v if klass(r) == "LOADING")
    if lc:
        print("loading rows by what was missing:")
        for k, n in lc.most_common():
            print("   %4d  %s" % (n, k))
    outc = Counter()
    misses, waited = [], []
    for cv, v in rows.items():
        v.sort(key=lambda r: r.get("t") or 0)
        final = next((r for r in v if klass(r) != "LOADING"), None)
        t_end = comp.get(cv) or mig.get(cv)
        if final is None:
            outc["LOADING MISS"] += 1
            misses.append((cv, v, t_end))
        else:
            outc[klass(final)] += 1
            if klass(v[0]) == "LOADING":
                waited.append((cv, v, final, t_end))
    print("\ncurve outcomes (first non-loading verdict): " + ", ".join("%s %d" % kv for kv in outc.most_common()))
    print("\n== curves that waited on loading, then got a verdict: %d" % len(waited))
    for cv, v, fin, t_end in sorted(waited, key=lambda x: x[1][0].get("t") or 0):
        print("  %s %s first trig rem %s -> after %.1f s: %s | wait_start %s hist %s s txs %s%s" % (
            hms(v[0].get("t")), str(v[0].get("mint") or cv)[:8], f3(v[0].get("rem_sol")),
            (fin.get("t") or 0) - (v[0].get("t") or 0), (fin.get("skip") or "FIRED")[:60],
            fin.get("rts_wait_start_s"), fin.get("rts_hist_s"), fin.get("rts_txs"),
            "" if not t_end else " | completed %.1f s after first trig" % (t_end - (v[0].get("t") or 0))))
    print("\n== LOADING MISSES (only loading skips, no answer before the curve left): %d" % len(misses))
    for cv, v, t_end in sorted(misses, key=lambda x: x[1][0].get("t") or 0):
        f, l = v[0], v[-1]
        print("\n  %s %s (curve %s) rows %d, rem first %s last %s, completed %s%s" % (
            hms(f.get("t")), str(f.get("mint") or cv)[:8], str(cv)[:8], len(v), f3(f.get("rem_sol")),
            f3(l.get("rem_sol")), hms(t_end),
            "" if not t_end else " = %.1f s after first trig" % (t_end - (f.get("t") or 0))))
        print("     last skip: %s" % (l.get("skip") or "")[:100])
        print("     history: state %s chunks %s txs %s credits %s | entered watch at %s SOL, %s s before first trig "
              "| history start delay %s s | load %s s | unread %s SOL" % (
                  l.get("rts_state"), l.get("rts_chunks"), l.get("rts_txs"), l.get("rts_credits"),
                  l.get("rts_watch_sol"), f.get("rts_watch_s"), l.get("rts_wait_start_s"), l.get("rts_hist_s"),
                  l.get("rts_unread_sol")))
        print("     holders: src %s age %s s reads %s err %s" % (
            l.get("top_src"), l.get("top_bal_age_s"), l.get("top_bal_reads"), l.get("top_bal_err")))
        print("     figures known then (stale / partial): rts_stale %s rts_partial %s top10_hist %s top1_hist %s "
              "| cuts rts %s top10 %s top1 %s" % (
                  f3(l.get("rts_stale")), f3(l.get("rts_partial")), f3(l.get("top10_hist")), f3(l.get("top1_hist")),
                  l.get("rts_cut"), l.get("top10_cut"), l.get("top1_cut")))
    if not misses:
        print("  none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
