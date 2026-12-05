"""Read-only: last N txs of the probe wallet -> network fee (incl. priority), SOL delta, and every SOL transfer out
(Jito tips show here). Usage: cd /root/ls && set -a; . ~/.shredenv; set +a; PYTHONPATH=/root/ls ~/sv/bin/python feecheck.py [N]"""
import os, sys
import probe
import sandwich as S

N = int(sys.argv[1]) if len(sys.argv) > 1 else 12
me = probe.JitoExecutor().me
sigs = S.rpc("getSignaturesForAddress", [me, {"limit": N}]) or []
print("wallet %s  last %d txs (newest first)" % (me, len(sigs)), flush=True)
tot_fee = tot_out = 0
for s in sigs:
    tx = S.rpc("getTransaction", [s["signature"], {"maxSupportedTransactionVersion": 0, "encoding": "jsonParsed",
                                                   "commitment": "confirmed"}])
    if not tx:
        print("  %s  not readable" % s["signature"][:10]); continue
    meta, msg = tx["meta"] or {}, tx["transaction"]["message"]
    keys = [k["pubkey"] if isinstance(k, dict) else k for k in msg["accountKeys"]]
    i = keys.index(me) if me in keys else 0
    delta = (meta["postBalances"][i] - meta["preBalances"][i]) / 1e9
    fee = (meta.get("fee") or 0) / 1e9
    outs = []
    for ins in msg.get("instructions", []):
        p = ins.get("parsed")
        if isinstance(p, dict) and p.get("type") == "transfer" and ins.get("program") == "system":
            inf = p.get("info", {})
            if inf.get("source") == me:
                outs.append((inf.get("destination", "")[:6], inf.get("lamports", 0) / 1e9))
    tot_fee += fee
    tot_out += sum(a for _, a in outs)
    print("  slot %s  %s  err %s  fee %.6f  delta %+.6f  transfers out %s" % (
        tx.get("slot"), s["signature"][:10], bool(meta.get("err")), fee, delta,
        ", ".join("%s %.6f" % o for o in outs) or "-"), flush=True)
print("sum: network fees %.6f SOL, SOL transfers out (tips + wSOL wraps) %.6f SOL" % (tot_fee, tot_out))
os._exit(0)
