#!/usr/bin/env python3
"""12-23 read-only: every LIVE bundle-trader (crew) trade in grad-ride.jsonl.
Per trade: landing lag (slots after the migration), tokens vs the lag-0 seed price, pool SOL in at our landing,
exit reason, trip % (pool value at the tripping read) vs realised % (crew ledger net / buy cost), slots from the
tripping read to the sell landing, booked net SOL. Usage: crewlive.py [grad-ride.jsonl] [--since UNIX_TS]"""
import json
import sys


def main():
    args = sys.argv[1:]
    since = 0.0
    if "--since" in args:
        i = args.index("--since")
        since = float(args[i + 1])
        del args[i:i + 2]
    path = args[0] if args else "/root/ls/prev2/grad-ride.jsonl"
    rows = []
    with open(path, "rb") as f:
        for ln in f:
            if b'crew' not in ln or b'garm_trade' not in ln:
                continue
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("kind") == "garm_trade" and r.get("crew") and (r.get("t") or 0) >= since:
                rows.append(r)
    hdr = ("time UTC", "mint", "lag", "vsLag0%", "poolIn", "exit", "trip%", "real%", "trip>sell", "net SOL", "note")
    print("%-19s %-8s %4s %8s %7s %-14s %7s %7s %9s %9s %s" % hdr)
    tot, n, wins = 0.0, 0, 0
    for r in rows:
        tp = r.get("tp") or {}
        sell = r.get("sell") or {}
        cost = (r.get("cost_lam") or 0) / 1e9
        net = r.get("true_net_sol")
        real = (100.0 * net / cost) if (net is not None and cost) else None
        ts = sell.get("sell_slot")
        tsl = (ts - tp["hit_slot"]) if (ts and tp.get("hit_slot")) else None
        note = []
        if not r.get("tokens"):
            note.append("no bag (%s)" % str(r.get("landed_err"))[:30])
        if r.get("late_watch"):
            note.append("late watch")
        if r.get("crew_ledger_unread"):
            note.append("ledger unread " + ",".join(r["crew_ledger_unread"]))
        if r.get("error"):
            note.append("ERR " + r["error"][:40])
        if r.get("bag_left") or r.get("sell_retry"):
            note.append("bag left/retry")
        import time as _t
        print("%-19s %-8s %4s %8s %7s %-14s %7s %7s %9s %9s %s" % (
            _t.strftime("%m-%d %H:%M:%S", _t.gmtime(r.get("t") or 0)), (r.get("mint") or "")[:8],
            r.get("land_slots_after_mig"), r.get("fill_vs_lag0_pct"), r.get("fill_pool_in_sol"), r.get("exit"),
            tp.get("hit_pct"), None if real is None else round(real, 2), tsl,
            None if net is None else "%+.4f" % net, "; ".join(note)))
        if net is not None:
            tot += net
            n += 1
            wins += net > 0
    print("live crew trades %d (with net %d), wins %d, booked net %+.4f SOL" % (len(rows), n, wins, tot))


if __name__ == "__main__":
    main()
