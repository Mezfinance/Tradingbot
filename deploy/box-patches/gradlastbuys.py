#!/usr/bin/env python3
"""Last N successful txs on a pump.fun bonding curve: slot, payer, curve SOL change, curve SOL after.
Answers 'what cap would have caught it': SOL left before the completing buy = 85.005 - SOL after the tx before it.
Read-only. RPC from env (RPC / HELIUS url), never printed. Usage: gradlastbuys.py CURVE [--n 12]"""
import json, os, sys, urllib.request

def rpc(url, m, p):
    r = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                               {"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(r, timeout=30).read()).get("result")

def main():
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    curve, n = a[0], int(a[a.index("--n") + 1]) if "--n" in a else 12
    url = os.environ.get("RPC") or os.environ.get("HELIUS_RPC") or ""
    if not url and os.environ.get("HELIUS_MAIN_KEY"):
        url = "https://mainnet.helius-rpc.com/?api-key=" + os.environ["HELIUS_MAIN_KEY"]
    if not url:
        sys.exit("no RPC in env: run set -a; . ~/.shredenv; set +a first")
    sigs = [s for s in rpc(url, "getSignaturesForAddress", [curve, {"limit": 40}]) or [] if not s.get("err")][:n]
    rows = []
    for s in sigs:
        tx = rpc(url, "getTransaction", [s["signature"], {"encoding": "json", "maxSupportedTransactionVersion": 1}])
        if not tx:
            continue
        msg, meta = tx["transaction"]["message"], tx["meta"]
        keys = msg["accountKeys"] + meta.get("loadedAddresses", {}).get("writable", []) + meta.get("loadedAddresses", {}).get("readonly", [])
        if curve not in keys:
            continue
        i = keys.index(curve)
        d = (meta["postBalances"][i] - meta["preBalances"][i]) / 1e9
        rows.append((tx["slot"], keys[0], d, meta["postBalances"][i] / 1e9, s["signature"]))
    print("slot        payer         curve dSOL   curve SOL after (incl rent)  sig")
    for slot, payer, d, after, sig in sorted(rows):
        print("%d  %-12s %+11.4f  %10.4f   %s" % (slot, payer[:12], d, after, sig[:16]))
    print("A buy's dSOL ~ SOL it put in (fee goes elsewhere). SOL left before the completing buy ~ that buy's dSOL;"
          " our cap must cover it + ~1.25% fee + slip.")

if __name__ == "__main__":
    main()
