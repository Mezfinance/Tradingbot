#!/usr/bin/env python3
"""01-01 Jerome: 'we react to a failed migration and then there's some kind of a block on the real migration'.
Read-only, no RPC. For every live bundle-trader buy since --since (garm_trade crew rows) and every bundle decision:

  A. per live buy: bag or no-bag (landing error), the shred migration slot we fired on, what the curve's WS state
     showed then (complete before the migration slot? SOL still needed), curve buys forwarded in that slot and their
     SOL (can they complete the curve?), and EVERY later shred migration message for the same curve (garm_shred_mig
     rows: slot, payer) = the real migration reaching grad_arm after our fire; garm_crew rows for the curve after
     ours (none = the running grad_arm's one-decision-per-curve rule dropped it).
  B. the same up-front signs over all bundle decisions (matched ones), so a rule like 'skip unless the curve was
     complete on WS, or the slot's buys cover what was left' can be judged on the winners too.

Usage: ~/sv/bin/python crewfail.py [--rows /root/ls/prev2/grad-ride.jsonl] [--since 2026-12-20T00:00]
"""
import argparse
import datetime as dt
import json


def rows(paths):
    for p in paths:
        with open(p, errors="replace") as fh:
            for ln in fh:
                if '"garm_' not in ln:
                    continue
                try:
                    yield json.loads(ln)
                except ValueError:
                    continue


def ts(t):
    try:
        return dt.datetime.fromtimestamp(float(t), dt.timezone.utc).strftime("%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return "?"


def err_of(r):
    e = r.get("landed_err")
    if not e:
        return "ok"
    try:
        i, c = e.get("InstructionError")
        return "ix%s %s" % (i, (c or {}).get("Custom", c) if isinstance(c, dict) else c)
    except Exception:  # noqa: BLE001
        return str(e)[:30]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", action="append", default=None)
    ap.add_argument("--since", default="2026-12-20T00:00")
    a = ap.parse_args()
    since = dt.datetime.strptime(a.since, "%Y-%m-%dT%H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
    trades, crews, migs = [], [], {}
    for r in rows(a.rows or ["/root/ls/prev2/grad-ride.jsonl"]):
        k, t = r.get("kind"), r.get("t") or 0
        if k == "garm_shred_mig" and r.get("curve"):
            migs.setdefault(r["curve"], []).append(r)
        if (t or 0) < since:
            continue
        if k == "garm_trade" and r.get("crew"):
            trades.append(r)
        if k in ("garm_crew", "garm_crew_repeat") or (k == "garm_trade" and r.get("crew")):
            crews.append(r)
    print("== A. live bundle buys since %s UTC: %d" % (a.since, len(trades)))
    for r in trades:
        c, s = r.get("curve"), r.get("slot") or 0
        later = sorted({(m.get("slot"), (m.get("payer") or "")[:8]) for m in migs.get(c, [])
                        if (m.get("slot") or 0) > s})
        after = [x for x in crews if x.get("curve") == c and (x.get("t") or 0) > (r.get("t") or 0)]
        rem, bsol = r.get("ws_rem_sol"), r.get("buy_sol_in_slot")
        print("  %s %s pool %s %s tokens %s | fired on shred mig slot %s payer %s, landed %s (+%s) | WS complete "
              "before mig %s, SOL left %s, slot buys %s x %s SOL%s | later shred migs %s | decisions after ours %s" % (
                  ts(r.get("t")), (r.get("mint") or "")[:8], (r.get("pool") or "")[:8],
                  "BAG" if r.get("tokens") else "NO-BAG " + err_of(r), r.get("tokens"), s, r.get("mig_payer"),
                  r.get("landed_slot"), r.get("land_slots_after_mig"), r.get("ws_complete_before_mig"), rem,
                  r.get("buys_in_slot"), bsol,
                  (" (covers left: %s)" % (bsol is not None and rem is not None and bsol >= 0.98 * rem)) if rem is not None
                  else "",
                  ", ".join("%s(+%s) %s" % (sl, sl - s, p) for sl, p in later) or "none",
                  len(after)))
    print("\n== B. up-front signs on every matched bundle decision (incl. skipped), by outcome where known")
    tot = {}
    for r in crews:
        if r.get("kind") == "garm_crew_repeat" or not r.get("match"):
            continue
        rem, bsol = r.get("ws_rem_sol"), r.get("buy_sol_in_slot")
        if r.get("ws_complete_before_mig"):
            sign = "WS complete before the mig slot"
        elif rem is None:
            sign = "curve not on our WS watch"
        elif (bsol or 0) >= 0.98 * rem:
            sign = "not complete, slot buys cover what was left"
        else:
            sign = "not complete, slot buys DON'T cover what was left"
        out = ("BAG" if r.get("tokens") else "NO-BAG") if r.get("kind") == "garm_trade" else "not traded"
        tot.setdefault(sign, {}).setdefault(out, 0)
        tot[sign][out] += 1
    for sign, d in sorted(tot.items()):
        print("  %-52s %s" % (sign, "  ".join("%s %d" % kv for kv in sorted(d.items()))))


if __name__ == "__main__":
    main()
