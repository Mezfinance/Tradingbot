#!/usr/bin/env python3
"""12-26 (coordinator, DAMIEN 7SqL35iV / curve Ab68YCHa): why did a ride buy leave the curve open?

Read-only. Prints the newest garm_trade row of the curve (push slot, tokens left at the push, our ask incl. headroom,
max SOL, landing slot, tokens we got, fast read, curve_after_buy, bail, open wait), then every successful curve tx from
the push slot - 3 to our landing + 3 in slot order: payer, buy / sell, SOL into the curve, tokens out of the curve, and
tokens LEFT on the curve after the tx (from the curve's token account). Ours is marked.

  cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; ~/sv/bin/python -u gradopen.py Ab68YCHa
RPC from env (RPC); about 2 + one call per tx in the window.
"""
import json
import os
import sys
import time
import urllib.request


def rpc(url, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for i in range(5):
        try:
            req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as f:
                return json.loads(f.read()).get("result")
        except Exception as e:  # noqa: BLE001
            if i == 4:
                print("  rpc %s failed: %s" % (method, repr(e)[:120]))
                return None
            time.sleep(1.5 * (i + 1))


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    pre = sys.argv[1]
    path = sys.argv[2] if len(sys.argv) > 2 else "grad-ride.jsonl"
    row = None
    for line in open(path, errors="replace"):
        if pre not in line or '"garm_trade"' not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == "garm_trade" and str(r.get("curve", "")).startswith(pre):
            row = r
    if not row:
        print("no garm_trade row for", pre)
        return
    keys = ("mint", "trigger", "slot", "rem_sol", "rt", "ask_tokens", "headroom_tokens", "headroom_pct",
            "curve_max_cost", "landed_slot", "landed_err", "landed_route", "tokens", "fast_read", "curve_after_buy",
            "open_wait_s", "bail", "exit", "true_net_sol", "cost_lam")
    print("== garm_trade %s" % row["curve"])
    for k in keys:
        if row.get(k) is not None:
            print("  %-16s %s" % (k, json.dumps(row[k])[:300]))
    url = os.environ.get("RPC")
    if not url:
        print("RPC not in env (set -a; . ~/.shredenv; set +a)")
        return
    curve, mint, ours = row["curve"], row.get("mint"), row.get("landed_sig")
    lo = (row.get("slot") or 0) - 3
    hi = (row.get("landed_slot") or row.get("slot") or 0) + 3
    sigs, before = [], None
    for _ in range(10):
        o = {"limit": 1000}
        if before:
            o["before"] = before
        page = rpc(url, "getSignaturesForAddress", [curve, o]) or []
        if not page:
            break
        for s in page:
            if lo <= s.get("slot", 0) <= hi and s.get("err") is None:
                sigs.append(s)
        before = page[-1]["signature"]
        if page[-1].get("slot", 0) < lo:
            break
    sigs.sort(key=lambda s: s["slot"])
    print("\n== successful curve txs, slots %d..%d (push %s, our landing %s): %d" % (
        lo, hi, row.get("slot"), row.get("landed_slot"), len(sigs)))
    print("  slot        payer     kind  SOL_in   tok_out_M  left_M   sig")
    for s in sigs:
        tx = rpc(url, "getTransaction", [s["signature"], {"encoding": "jsonParsed", "commitment": "confirmed",
                                                         "maxSupportedTransactionVersion": 1}])
        if not tx:
            print("  %-11s tx unreadable %s" % (s["slot"], s["signature"][:16]))
            continue
        meta = tx.get("meta") or {}
        ks = [(k.get("pubkey") if isinstance(k, dict) else k) for k in tx["transaction"]["message"]["accountKeys"]]
        payer = ks[0] if ks else "?"
        dsol = 0.0
        if curve in ks:
            i = ks.index(curve)
            dsol = (meta["postBalances"][i] - meta["preBalances"][i]) / 1e9
        def bal(lst):
            for b in lst or []:
                if b.get("owner") == curve and (not mint or b.get("mint") == mint):
                    return int(b["uiTokenAmount"]["amount"])
            return None
        t0, t1 = bal(meta.get("preTokenBalances")), bal(meta.get("postTokenBalances"))
        dtok = (t0 - t1) / 1e12 if t0 is not None and t1 is not None else None
        kind = "buy" if dsol > 0 else ("sell" if dsol < 0 else "other")
        print("  %-11s %-9s %-5s %8.4f %10s %8s %s%s" % (
            s["slot"], payer[:8], kind, dsol, "%.3f" % dtok if dtok is not None else "?",
            "%.3f" % (t1 / 1e12) if t1 is not None else "?", s["signature"][:16],
            "   <== OURS" if s["signature"] == ours else ""))
    print("\n(tokens in millions, 6 decimals; ask_tokens / rt in the row are raw units: / 1e12 = millions)")


if __name__ == "__main__":
    main()
