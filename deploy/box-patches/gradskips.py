#!/usr/bin/env python3
"""gradskips.py: why did the ride sniper not trade? Read-only, no RPC, no credits.

Usage: python3 gradskips.py [--restart HH:MM[:SS]] [--date YYYY-MM-DD] [--file grad-ride.jsonl] [--log grad-ride.log]

Windows: since the restart (to now), the same clock hours on the two days before, and the 3 h before the restart.
Per window: ride triggers (curve within the cap = rows kind 'garm' mode 'ride'), skips by reason, ride buys sent
(garm_trade mode ride) with exit / net / error. Then one line per ride trigger since the restart.
Also prints grad_rts credit-cap / budget / too-busy log lines since the restart.
"""
import argparse
import calendar
import json
import re
import sys
import time
from collections import Counter, defaultdict


def reason(skip):
    s = skip or ""
    if s.startswith("rts unknown") or s.startswith("top10 unknown"):
        m = re.search(r"history (\w+)", s)
        return "unknown (%s)" % (m.group(1) if m else "?")
    if s.startswith("rts "):
        return "rts over cut"
    if s.startswith("top10 "):
        return "top10 over cut"
    if s.startswith("wallet"):
        return "wallet short"
    if s.startswith("busy"):
        return "busy"
    if "dust" in s:
        return "dust"
    if s.startswith("max loss"):
        return "max loss reached"
    if s.startswith("max trades"):
        return "max trades reached"
    if "measure only" in s:
        return "measure only"
    if s.startswith("stale"):
        return "stale"
    if s.startswith("halt"):
        return "halt file"
    return "other: " + s[:50]


def hm(t):
    return time.strftime("%m-%d %H:%M:%S", time.gmtime(t))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--restart", default="06:53:42")
    ap.add_argument("--date", default=time.strftime("%Y-%m-%d", time.gmtime()))
    ap.add_argument("--file", default="/root/ls/prev2/grad-ride.jsonl")
    ap.add_argument("--log", default="/root/ls/prev2/grad-ride.log")
    a = ap.parse_args()
    hhmmss = (a.restart + ":00")[:8] if a.restart.count(":") == 1 else a.restart
    r0 = calendar.timegm(time.strptime(a.date + " " + hhmmss, "%Y-%m-%d %H:%M:%S"))
    now = time.time()
    span = now - r0
    wins = [("SINCE RESTART", r0, now), ("3 h BEFORE", r0 - 3 * 3600, r0),
            ("SAME HOURS -1 day", r0 - 86400, r0 - 86400 + span), ("SAME HOURS -2 days", r0 - 172800, r0 - 172800 + span)]
    trig = defaultdict(list)
    trades = defaultdict(list)
    lo = r0 - 172800 - 3600
    with open(a.file, "rb") as f:
        for line in f:
            if b'"ride"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t = r.get("t") or 0
            if t < lo or r.get("mode") != "ride":
                continue
            for name, w0, w1 in wins:
                if w0 <= t < w1:
                    if r.get("kind") == "garm":
                        trig[name].append(r)
                    elif r.get("kind") == "garm_trade":
                        trades[name].append(r)
    print("restart %s UTC, now %s UTC, window %.1f h" % (hm(r0), hm(now), span / 3600))
    for name, w0, w1 in wins:
        rows = trig[name]
        curves = len({r.get("curve") for r in rows})
        sk = Counter(reason(r["skip"]) for r in rows if r.get("skip"))
        nos = sum(1 for r in rows if not r.get("skip"))
        print("\n== %s  %s .. %s UTC: ride triggers %d (%d curves), skips %d, trigger rows without skip %d, buys sent %d"
              % (name, hm(w0), hm(w1), len(rows), curves, sum(sk.values()), nos, len(trades[name])))
        for k, v in sk.most_common():
            print("   %4d  %s" % (v, k))
        for r in trades[name]:
            print("   BUY %s %s rem %s exit %s net %s err %s" % (
                hm(r.get("t") or 0), str(r.get("mint") or r.get("curve"))[:8], r.get("rem_sol"), r.get("exit"),
                r.get("true_net_sol"), str(r.get("error"))[:60]))
    print("\n== every ride trigger since the restart (one line per row; the same curve can repeat while history loads)")
    for r in trig["SINCE RESTART"]:
        rts = r.get("rts")
        top = r.get("top10")
        print("  %s %s rem %.3f rts %s (%s, chunks %s) top10 %s trig %s -> %s" % (
            hm(r.get("t") or 0), str(r.get("mint") or r.get("curve"))[:8], r.get("rem_sol") or 0,
            "%.3f" % rts if isinstance(rts, (int, float)) else rts, r.get("rts_state"), r.get("rts_chunks"),
            "%.3f" % top if isinstance(top, (int, float)) else top, r.get("trigger"),
            (r.get("skip") or "FIRED")[:90]))
    print("\n== grad_rts caps / day budget / too busy (log, last 8) and the newest credit line")
    import subprocess
    for cmd in ("grep -a -c -E 'day credit cap|history capped|too busy' %s" % a.log,
                "grep -a -E 'day credit cap|history capped|too busy' %s | tail -8" % a.log,
                "grep -a 'rts history:' %s | tail -2" % a.log):
        out = subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout.rstrip()
        print("  " + (out.replace("\n", "\n  ") if out else "(none)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
