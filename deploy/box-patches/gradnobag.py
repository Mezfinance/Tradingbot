#!/usr/bin/env python3
"""Why ride fires end as 'no bag' (12-20, Jerome: 'we seem to be missing a lot of the 1.5 sol trades to no bag').

Read-only. Reads grad-ride.jsonl (garm_trade ride rows + skip rows) since --hours ago and prints:
  1. outcome counts: BAG / no bag (our buy landed with an error, by error) / no bag (our buy never landed)
  2. ride skips by reason in the same window
  3. per no-bag trade: push slot, our landing slot + error, and the curve's successful txs from the push slot
     to our landing (or push + 30 when we never landed): how many, the first one's slot / payer / signature,
     i.e. who got the curve before us and how many slots ahead.
RPC from env RPC (set -a; . ~/.shredenv; set +a). ~1 getSignaturesForAddress + up to 2 getTransaction per no-bag.

usage: gradnobag.py [grad-ride.jsonl] [--hours 12] [--n 25] [--no-chain]
"""
import json
import os
import sys
import time
import urllib.request
from collections import Counter

PUMP_ERR = {6002: "TooMuchSolRequired (price moved past max cost)", 6005: "BondingCurveComplete (someone completed first)",
            3012: "AccountNotInitialized", 1: "insufficient funds"}


def rpc(method, params):
    url = os.environ.get("RPC")
    if not url:
        raise SystemExit("RPC not set: run  set -a; . ~/.shredenv; set +a  first")
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"Content-Type": "application/json"})
    for i in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read()).get("result")
        except Exception:  # noqa: BLE001
            time.sleep(1 + i)
    return None


def err_code(err):
    """{'InstructionError': [i, {'Custom': n}]} -> n; else str."""
    if not err:
        return None
    try:
        ie = err.get("InstructionError")
        if ie and isinstance(ie[1], dict) and "Custom" in ie[1]:
            return ie[1]["Custom"]
        return json.dumps(ie[1] if ie else err)[:60]
    except Exception:  # noqa: BLE001
        return str(err)[:60]


def err_name(code):
    return "%s %s" % (code, PUMP_ERR.get(code, "")) if isinstance(code, int) else str(code)


def payer(sig):
    tx = rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                      "commitment": "confirmed"}]) or {}
    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    return keys[0] if keys else None


def chain(curve, lo, hi, ours):
    """Successful curve txs with lo <= slot <= hi (newest-first pages, up to 4)."""
    out, before = [], None
    for _ in range(4):
        p = [curve, {"limit": 1000, "commitment": "confirmed"}]
        if before:
            p[1]["before"] = before
        page = rpc("getSignaturesForAddress", p) or []
        if not page:
            break
        for s in page:
            if lo <= (s.get("slot") or 0) <= hi and s.get("err") is None and s.get("signature") not in ours:
                out.append(s)
        if (page[-1].get("slot") or 0) < lo:
            break
        before = page[-1]["signature"]
    return sorted(out, key=lambda s: s.get("slot") or 0)


def main(a):
    path = next((x for x in a if not x.startswith("--") and x.endswith(".jsonl")), "grad-ride.jsonl")

    def opt(k, d):
        return type(d)(a[a.index(k) + 1]) if k in a else d
    hours, nshow, use_chain = opt("--hours", 12.0), opt("--n", 25), "--no-chain" not in a
    t_min = time.time() - hours * 3600
    trades, skips = [], Counter()
    for line in open(path):
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001
            continue
        t = r.get("t_wall") or r.get("ts") or r.get("t") or 0
        if t and t < t_min:
            continue
        if r.get("kind") == "garm_trade" and r.get("ride"):
            trades.append(r)
        elif r.get("skip") and (r.get("mode") in (None, "ride")) and r.get("skip") != "not armed":
            skips[r["skip"][:60]] += 1
    out = Counter()
    nobag = []
    for r in trades:
        if r.get("tokens"):
            out["BAG"] += 1
        elif r.get("error") and not r.get("landed_slot"):
            out["no bag: exception " + r["error"][:50]] += 1
            nobag.append(r)
        elif r.get("landed_slot"):
            out["no bag: our buy LANDED with error " + err_name(err_code(r.get("landed_err")))] += 1
            nobag.append(r)
        else:
            out["no bag: our buy NEVER landed (resent 3 s, then waited)"] += 1
            nobag.append(r)
    print("== ride fires in the last %.0f h: %d" % (hours, len(trades)))
    for k, v in out.most_common():
        print("   %4d  %s" % (v, k))
    print("== ride skips (no fire) in the same window: %d" % sum(skips.values()))
    for k, v in skips.most_common(12):
        print("   %4d  %s" % (v, k))
    if not nobag:
        return 0
    print("== no-bag details (newest %d)  push = WS push slot we fired on" % min(nshow, len(nobag)))
    gaps = []
    for r in nobag[-nshow:]:
        curve, push, land = r.get("curve"), r.get("slot") or 0, r.get("landed_slot")
        ours = set()
        for v in r.get("variants") or []:
            ours.update(v.get("sigs") or [])
            if v.get("sig"):
                ours.add(v["sig"])
        line = "%s %s rem %.3f SOL trig %s | push %s | land %s (%s) err %s" % (
            time.strftime("%m-%d %H:%M:%S", time.gmtime(r.get("t_wall") or r.get("t") or 0)), (r.get("mint") or "")[:8],
            r.get("rem_sol") or 0, r.get("trigger"), push, land, ("+%d" % (land - push)) if land and push else "-",
            err_name(err_code(r.get("landed_err"))) if land else "never landed")
        print(line)
        if not (use_chain and curve and push):
            continue
        hi = land if land else push + 30
        rows = chain(curve, push, hi, ours)
        if not rows:
            print("      no other successful curve tx from push to %s" % hi)
            continue
        f = rows[0]
        gaps.append((land or hi) - f["slot"])
        print("      %d other successful curve txs in slots %s..%s; first at %s (%s slots before our %s), payer %s" % (
            len(rows), push, hi, f["slot"], (land or hi) - f["slot"], "landing" if land else "window end",
            (payer(f["signature"]) or "?")[:8]))
        print("      https://solscan.io/tx/%s" % f["signature"])
    if gaps:
        gaps.sort()
        print("== first rival tx ahead of our landing by: median %s slots, min %s, max %s (n %d)" % (
            gaps[len(gaps) // 2], gaps[0], gaps[-1], len(gaps)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
