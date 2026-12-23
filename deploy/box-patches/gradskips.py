#!/usr/bin/env python3
"""gradskips.py: why did the ride sniper not trade? Read-only, no RPC, no credits.

Usage: python3 gradskips.py [--restart HH:MM[:SS]] [--date YYYY-MM-DD] [--file grad-ride.jsonl] [--log grad-ride.log]

Windows: since the restart (to now), the same clock hours on the two days before, and the 3 h before the restart.
Per window: ride triggers (curve within the cap = rows kind 'garm' mode 'ride'), skips by reason, ride buys sent
(garm_trade mode ride) with exit / net / error. Then one line per ride trigger since the restart.
Also prints grad_rts credit-cap / budget / too-busy log lines since the restart.

COMPLETIONS WITH NO RIDE DECISION (the dashboard's '-' rows): every completion since --since (default: the 3 h
before the restart) in gradlive's grad-completions.jsonl (or --mints PREFIXES) with no ride row, explained from
grad_arm's own rows: garm_shred_seen (each forwarded shred buy on the curve within cap + 2 SOL, with the SOL left on
the LAST WS state before it = rem_ws), garm_ws_lag (first WS push showing it complete; first_push_slot = the first
push grad_arm ever got for the curve), garm_shred_mig, and grad_rts log lines. Verdicts:
  NEVER SEEN       no shred buy within cap+2 and no complete-push row (garm_ws_lag is not written when the
                   migration already drained the curve in that push, so a same-slot migration also lands here)
  FIRST PUSH COMPLETE  the first push grad_arm got already showed it complete (jumped from outside the window)
  JUMPED PAST CAP  last WS state before completion had > cap left (one buy / one slot took it past the cap)
  INSIDE CAP, NO ROW   a WS state <= cap was seen but no ride row -> look closer (possible bug)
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
    ap.add_argument("--comps", default="/root/ls/prev2/grad-completions.jsonl")
    ap.add_argument("--cap", type=float, default=None, help="ride cap SOL (default GRAD_COMPLETE_MAX_SOL of the "
                    "running grad_arm, else 3)")
    ap.add_argument("--mints", default="", help="comma list of mint prefixes (default: every completion since "
                    "the 3 h before the restart with no ride row)")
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
    c_lo = r0 - 3 * 3600
    side = defaultdict(lambda: defaultdict(list))      # curve -> kind -> rows (since c_lo)
    ride_curves = set()
    with open(a.file, "rb") as f:
        for line in f:
            side_row = (b'garm_shred_seen' in line or b'garm_ws_lag' in line or b'garm_shred_mig' in line)
            if b'"ride"' not in line and not side_row:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t = r.get("t") or 0
            if side_row:
                if r.get("kind") in ("garm_shred_seen", "garm_ws_lag", "garm_shred_mig"):
                    side[r.get("curve")][r["kind"]].append(r)
                continue
            if t >= c_lo and r.get("mode") == "ride":
                ride_curves.add(r.get("curve"))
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
    cap = a.cap
    if cap is None:
        cap = 3.0
        try:
            import subprocess
            pid = subprocess.run("pgrep -f '[g]rad_arm.py run' | head -1", shell=True, capture_output=True,
                                 text=True).stdout.strip()
            if pid:
                env = open("/proc/%s/environ" % pid, "rb").read().split(b"\0")
                for e in env:
                    if e.startswith(b"GRAD_COMPLETE_MAX_SOL="):
                        cap = float(e.split(b"=", 1)[1])
        except Exception:  # noqa: BLE001
            pass
    comps = []
    try:
        with open(a.comps) as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("kind") == "complete" and (r.get("t_complete") or 0) >= c_lo:
                    comps.append(r)
    except OSError as e:
        print("\n(no %s: %r)" % (a.comps, e))
    want = [m.strip() for m in a.mints.split(",") if m.strip()]
    if want:
        comps = [r for r in comps if any(str(r.get("mint") or "").startswith(w) or
                                          str(r.get("curve") or "").startswith(w) for w in want)]
    else:
        comps = [r for r in comps if r.get("curve") not in ride_curves]
    print("\n== COMPLETIONS WITH NO RIDE DECISION since %s UTC (cap %.2f SOL): %d" % (hm(c_lo), cap, len(comps)))
    verdicts = Counter()
    for r in sorted(comps, key=lambda x: x.get("t_complete") or 0):
        cv = r.get("curve")
        d = side.get(cv, {})
        seen = [x for x in d.get("garm_shred_seen", []) if x.get("bkind") != "touch"
                and (x.get("t") or 0) <= (r.get("t_complete") or 0) + 5]
        lag = (d.get("garm_ws_lag") or [None])[0]
        mig = (d.get("garm_shred_mig") or [None])[0]
        last = seen[-1] if seen else None
        rems = [x.get("rem_ws") for x in seen if isinstance(x.get("rem_ws"), (int, float))]
        if lag is None and not seen:
            v = "NEVER SEEN"
        elif rems and min(rems) <= cap:
            v = "INSIDE CAP, NO ROW"
        elif lag is not None and lag.get("first_push_slot") is not None and lag.get("first_push_slot") == lag.get("ws_slot"):
            v = "FIRST PUSH COMPLETE"
        elif rems:
            v = "JUMPED PAST CAP"
        else:
            v = "NO NEAR-CAP STATE LOGGED (WS seen, no shred buy within cap+2)"
        verdicts[v] += 1
        print("\n  %s %s %s (curve %s) real %s SOL, seen_before %s -> %s" % (
            hm(r.get("t_complete") or 0), (r.get("symbol") or "?")[:10], str(r.get("mint"))[:8], str(cv)[:8],
            r.get("real_sol"), r.get("seen_before"), v))
        if lag:
            print("     ws_lag: complete push slot %s, first push slot %s, shred buys seen %s, touches %d%s" % (
                lag.get("ws_slot"), lag.get("first_push_slot"), lag.get("shred_buys_seen"), len(lag.get("touches") or []),
                ", completing top-level buy seen before watching" if lag.get("unwatched_cb") else ""))
        for x in seen[-4:]:
            print("     shred buy %s slot %s pos %s %s a0 %s | last WS state slot %s had %.3f SOL left" % (
                hm(x.get("t") or 0), x.get("slot"), x.get("pos"), x.get("bkind"), x.get("a0"), x.get("ws_slot"),
                x.get("rem_ws") or 0))
        if mig:
            print("     migration slot %s at %s" % (mig.get("slot"), hm(mig.get("t") or 0)))
        try:
            import subprocess
            out = subprocess.run("grep -a -F '[grts] %s' %s | tail -2" % (str(cv)[:8], a.log), shell=True,
                                 capture_output=True, text=True).stdout.rstrip()
            if out:
                print("     " + out.replace("\n", "\n     "))
        except Exception:  # noqa: BLE001
            pass
    if comps:
        print("\n  verdicts: " + ", ".join("%s %d" % kv for kv in verdicts.most_common()))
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
