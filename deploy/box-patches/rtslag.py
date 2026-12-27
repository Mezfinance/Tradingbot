#!/usr/bin/env python3
"""rtslag.py (12-26, coordinator: why were 4 of 6 judged ride coins still 'history new' when they reached the cap?).

Read-only, no RPC. For every ride coin judged since the running grad_arm started (or --since UTC epoch), prints:
  * first balance read (= first watch at <= GRAD_RTS_START_SOL; the row also gives history state then),
  * the history checkpoint (grad-rts/<curve>.json): state, txs, credits, pages, t_start (load began), t_ready,
    and t_watch / watch_sol when the new grad_rts wrote them,
  * every gated row for the coin (time, SOL left, verdict, rts state) = whether it was re-judged after history,
  * [grts] log lines for the coin (retries, failures, 'too busy'),
  * the migration if the sniper saw it (garm_shred_mig).
Then the history queue picture: per minute history calls, errors and states from grad-rpc-min.jsonl.
Run in /root/ls/prev2:  ~/sv/bin/python -u rtslag.py [--since EPOCH] [--curves PREFIX,...]  (curve OR mint prefixes, 12-27)
"""
import argparse
import json
import os
import subprocess
import time


def rows(path, t0):
    out = []
    try:
        for line in open(path, errors="ignore"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and (r.get("t") or 0) >= t0:
                out.append(r)
    except OSError:
        pass
    return out


def hms(t):
    return time.strftime("%H:%M:%S", time.gmtime(t)) if t else "-"


def f3(x):
    return "?" if x is None else "%.3f" % x


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", type=float, default=None)
    ap.add_argument("--curves", default="")
    ap.add_argument("--dir", default=".")
    a = ap.parse_args()
    os.chdir(a.dir)
    t0 = a.since
    if t0 is None:
        pid = subprocess.getoutput("pgrep -f '[g]rad_arm.py run' | head -1").strip()
        up = int(subprocess.getoutput("ps -o etimes= -p " + pid).strip() or 0) if pid else 0
        t0 = time.time() - up if up else time.time() - 3 * 3600
    print("since %s UTC" % hms(t0))
    R = rows("grad-ride.jsonl", t0)
    want = [c for c in a.curves.split(",") if c]
    judged = {}
    for r in R:
        if r.get("kind") == "garm" and r.get("mode") == "ride" and r.get("curve"):
            judged.setdefault(r["curve"], []).append(r)
    mints = {c: next((x.get("mint") for x in J if x.get("mint")), "") or "" for c, J in judged.items()}
    curves = [c for c in judged if not want or any(c.startswith(w) or mints[c].startswith(w) for w in want)]
    hold = {}
    mig = {}
    for r in R:
        c = r.get("curve")
        if r.get("kind") == "garm_holders" and c and c not in hold:
            hold[c] = r
        if r.get("kind") == "garm_shred_mig" and c and c not in mig:
            mig[c] = r
    log = []
    try:
        log = [ln.rstrip() for ln in open("grad-ride.log", errors="ignore") if "[grts]" in ln]
    except OSError:
        pass
    for c in curves:
        J = judged[c]
        print("\n== %s mint %s (%d gated rows)" % (c, mints.get(c, "")[:12], len(J)))
        h = hold.get(c)
        if h:
            print("  first balance read %s | history then %s | top10 %s" % (
                hms(h["t"]), h.get("hist_state"), f3(h.get("top10"))))
        else:
            print("  no balance-read row (never watched at <= start SOL in this run?)")
        try:
            ck = json.load(open(os.path.join("grad-rts", c + ".json")))
        except (OSError, ValueError):
            ck = None
        if ck:
            ch = ck.get("chunks") or []
            print("  checkpoint: state %s | txs %s | credits %s | pages %s | chunks %d/%d | watch %s at %s SOL | load "
                  "began %s | ready %s | first slot %s start slot %s" % (
                      ck.get("state"), ck.get("txs"), ck.get("credits"), ck.get("pages"),
                      sum(1 for x in ch if x.get("done")), len(ch), hms(ck.get("t_watch")), f3(ck.get("watch_sol")),
                      hms(ck.get("t_start")), hms(ck.get("t_ready")), ck.get("first_slot"), ck.get("start_slot")))
            if ck.get("err"):
                print("  checkpoint err: %s" % ck["err"][:150])
        else:
            print("  no checkpoint file")
        for r in J:
            print("  gated %s left %s | rts %s %s %s | top10 %s top1 %s | %s" % (
                hms(r["t"]), f3(r.get("rem_sol")), f3(r.get("rts")), r.get("rts_state"), r.get("rts_chunks"),
                f3(r.get("top10")), f3(r.get("top1")), (r.get("skip") or r.get("reason") or "FIRED")[:70]))
            if r.get("rts_watch_s") is not None:
                print("     watched %ss before at %s SOL, load began %ss after watch, unread %s SOL" % (
                    r.get("rts_watch_s"), r.get("rts_watch_sol"), r.get("rts_wait_start_s"),
                    r.get("rts_unread_sol")))
        for ln in [x for x in log if c[:8] in x][-8:]:
            print("  log: " + ln[:160])
        m = mig.get(c)
        print("  migration seen %s" % hms(m["t"]) if m else "  no migration row")
    M = rows("grad-rpc-min.jsonl", t0)
    if M:
        print("\n== history per minute (calls / errors / kinds / states)")
        for m in M:
            print("  %s calls %3d err %3d %s | %s" % (hms(m["t"]), m.get("rts_calls") or 0, m.get("rts_errors") or 0,
                                                   m.get("rts_err_kinds") or "", m.get("rts_state") or ""))


if __name__ == "__main__":
    main()
