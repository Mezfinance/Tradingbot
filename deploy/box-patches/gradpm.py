#!/usr/bin/env python3
"""Post mortem of recent ride trades + the scorer's state (12-20, Jerome: 'quick post mortem on the coins and their
paths as well as the general state of the scorer'; 3 trades landed, all trail stops, ~-10% / ~-0.4 SOL each).

READ-ONLY, no RPC: reads grad-ride.jsonl (+ grad-marks.jsonl if present) in the sniper dir.

Per landed ride trade in the window:
  entry (rem SOL at trigger, cost, rts, top10, trigger), migration (seen by, s after our landing), the hold path
  (every pool read: s after the migration was seen, % vs cost incl. pool fee) shown at ~0.5 s steps + every new
  peak / trough, peak / trough with times, trail level at the exit, true net SOL / %, study class + big buy in the
  migration slot (garm_ride_after), hold-after (+5..300 s after our sell, vs what we sold at) and gradmarks
  (net if sold at +0..300 s after the migration).
Scorer state in the window: ride triggers, skip reasons, rts / top10 states and values of the curves that
passed, trade outcomes, transfers.

usage: gradpm.py [grad-ride.jsonl] [--hours 3] [--n 10] [--step 0.5]
"""
import json
import os
import sys
import time
from collections import Counter


def opt(a, name, default, cast=float):
    return cast(a[a.index(name) + 1]) if name in a and a.index(name) + 1 < len(a) else default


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


def ts(t):
    return time.strftime("%H:%M:%S", time.gmtime(t)) if t else "?"


def f(x, nd=3):
    return "-" if x is None else (("%." + str(nd) + "f") % x if isinstance(x, (int, float)) else str(x))


def path_lines(path, step, trail):
    """Path at ~step s plus every new peak / trough; returns (lines, peak, peak_s, trough, trough_s)."""
    out, last_t, peak, trough, pk_s, tr_s = [], None, None, None, None, None
    for t, slot, pct in path:
        tag = ""
        if peak is None or pct > peak:
            peak, pk_s, tag = pct, t, " PEAK"
        if trough is None or pct < trough:
            trough, tr_s, tag = pct, t, tag + " LOW"
        if last_t is None or t - last_t >= step or tag:
            out.append("%6.2fs slot %s %+7.2f%%%s" % (t, slot, pct, tag))
            last_t = t
    return out, peak, pk_s, trough, tr_s


def main(argv):
    a = list(argv)
    path = a[0] if a and not a[0].startswith("--") else "grad-ride.jsonl"
    hours, n, step = opt(a, "--hours", 3.0), opt(a, "--n", 10, int), opt(a, "--step", 0.5)
    rows = load(path)
    t_lo = time.time() - hours * 3600
    d = os.path.dirname(os.path.abspath(path))
    marks = {}
    mp = os.path.join(d, "grad-marks.jsonl")
    if os.path.exists(mp):
        for r in load(mp):
            if r.get("mint"):
                marks[r["mint"]] = r
    after = {r.get("curve"): r for r in rows if r.get("kind") == "garm_ride_after" and r.get("curve")}
    hold = {r.get("curve"): r for r in rows if r.get("kind") == "garm_ride_hold" and r.get("curve")}
    trades = [r for r in rows if r.get("kind") == "garm_trade" and r.get("ride") and (r.get("t") or 0) >= t_lo]
    landed = [r for r in trades if r.get("tokens") and not r.get("landed_err")]
    print("POST MORTEM %s: last %.1f h, ride trades %d (bag %d)" % (os.path.basename(path), hours, len(trades),
                                                                  len(landed)))
    for r in landed[-n:]:
        tp = r.get("tp") if isinstance(r.get("tp"), dict) else {}
        cost = tp.get("cost_sol") or ((r.get("cost_lam") or 0) / 1e9) or None
        net = r.get("true_net_sol")
        af, hd = after.get(r.get("curve")) or {}, hold.get(r.get("curve")) or {}
        ms = r.get("mig_seen") or {}
        print("\n=== %s %s  %s" % (ts(r.get("t")), r.get("mint"), r.get("exit")))
        print("  entry: trigger %s, rem %s SOL at trigger, cost %s SOL, tokens %s, rts %s, top10 %s, landed %s slot %s"
              % (r.get("trigger"), f(r.get("rem_sol")), f(cost, 4), r.get("tokens"), f(r.get("rts")),
                 f(r.get("top10")), r.get("landed_route"), r.get("landed_slot")))
        print("  migration: by %s, %s s after our landing, slot %s | study class %s, big buy in mig slot %s SOL, "
              "rival fails %s, sell %s slots after mig" % (
                  ms.get("by"), f(ms.get("s_after_land"), 2), ms.get("slot"), af.get("study_class"),
                  f(af.get("big_buy_sol"), 2), af.get("rival_fails"), af.get("sell_after_mig_slots")))
        if tp:
            pth = tp.get("path") or []
            lines, pk, pk_s, lo, lo_s = path_lines(pth, step, tp.get("trail_pct"))
            print("  hold: %d reads, poll %s s, SL %s from +%s s, trail %s, read gap p50/p95 %s/%s s" % (
                tp.get("reads"), tp.get("poll_s"), tp.get("sl_pct"), tp.get("sl_delay_s"), tp.get("trail_pct"),
                (tp.get("gap_s") or {}).get("p50"), (tp.get("gap_s") or {}).get("p95")))
            if tp.get("hit"):
                trl = None
                if tp.get("which") == "trail" and pk is not None and tp.get("trail_pct"):
                    trl = 100 * ((1 + pk / 100.0) * (1 - tp["trail_pct"] / 100.0) - 1)
                print("  EXIT %s at +%s s: read %+.2f%% (peak %+.2f%% at %s s -> trail line %s%%), low %+.2f%% at %s s"
                      % (tp.get("which"), tp.get("s_to_hit"), tp.get("hit_pct"), pk if pk is not None else 0,
                         pk_s, f(trl, 2), lo if lo is not None else 0, lo_s))
            else:
                print("  hold end: best %s%% at %s s, worst %s%% at %s s, last %s%%" % (
                    tp.get("best_pct"), tp.get("best_s"), tp.get("worst_pct"), tp.get("worst_s"), tp.get("last_pct")))
            for ln in lines[:80]:
                print("    " + ln)
            if len(lines) > 80:
                print("    ... %d more lines" % (len(lines) - 80))
        sell = r.get("sell") or {}
        print("  sell: sold_by %s, slot %s (sent slot %s, %d tries) | TRUE NET %s SOL (%s%%)" % (
            sell.get("sold_by"), sell.get("sell_slot"), sell.get("send_slot"), len(sell.get("tries") or []), f(net, 4),
            f(100 * net / cost, 1) if net is not None and cost else "-"))
        if hd.get("hold"):
            print("  hold-after (vs our sell): " + " | ".join(
                "+%ss %s" % (int(x["d"]), ("%+.1f%%" % x["vs_sold_pct"]) if x.get("vs_sold_pct") is not None
                             else x.get("err")) for x in hd["hold"]))
        mk = marks.get(r.get("mint"))
        if mk and mk.get("marks"):
            print("  net if sold at +s after the migration (gradmarks): " + " | ".join(
                "+%s %s" % (x.get("s"), ("%+.1f%%" % x["pct"]) if x.get("pct") is not None else x.get("err"))
                for x in mk["marks"]))

    # scorer state
    trig = [r for r in rows if r.get("kind") == "garm" and (r.get("t") or 0) >= t_lo]
    ride = [r for r in trig if r.get("mode") == "ride"] or trig
    ride = ride + trades     # a fired trigger's row becomes the garm_trade row (kind changes), so add them back
    print("\n== SCORER (last %.1f h): %d ride triggers on %d curves" % (
        hours, len(ride), len({r.get("curve") for r in ride})))
    sk = Counter((r.get("skip") or ("FIRED" if r.get("kind") == "garm_trade" else "no skip, not fired"))[:60]
                 for r in ride)
    for k, v in sk.most_common(15):
        print("   %4d  %s" % (v, k))
    print("   rts states: %s" % dict(Counter(r.get("rts_state") for r in ride if "rts_state" in r)))
    rv = sorted(r["rts"] for r in ride if r.get("rts") is not None)
    tv = sorted(r["top10"] for r in ride if r.get("top10") is not None)
    if rv:
        print("   rts values: n %d, median %.3f, <= 0.30: %d" % (len(rv), rv[len(rv) // 2], sum(1 for x in rv if x <= 0.30)))
    if tv:
        print("   top10 values: n %d, median %.3f, < 0.5: %d" % (len(tv), tv[len(tv) // 2], sum(1 for x in tv if x < 0.5)))
    cr = [r.get("rts_credits") for r in ride if r.get("rts_credits")]
    if cr:
        print("   rts credits on trigger rows: sum %d, max %d (per curve, counted once per row)" % (sum(cr), max(cr)))
    oc = Counter()
    for r in trades:
        oc["bag" if r.get("tokens") and not r.get("landed_err") else
           "landed err %s" % json.dumps(r.get("landed_err"))[:50] if r.get("landed_err") else "not landed"] += 1
    print("   trade outcomes: %s" % dict(oc))
    ex = Counter(r.get("exit") for r in landed)
    nets = [r.get("true_net_sol") for r in landed if r.get("true_net_sol") is not None]
    print("   landed exits: %s | net sum %s SOL, mean %s" % (dict(ex), f(sum(nets), 4) if nets else "-",
                                                           f(sum(nets) / len(nets), 4) if nets else "-"))
    tr = [r for r in rows if r.get("kind") == "garm_transfer" and (r.get("t") or 0) >= t_lo]
    if tr:
        print("   transfers: " + ", ".join("%s %+.4f" % (ts(r.get("t")), r.get("delta_sol") or 0) for r in tr))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
