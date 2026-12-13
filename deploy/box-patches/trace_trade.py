"""Trace one dip trade on-chain (read-only, 12-12): our wallet's txs on the pool around the trade, then every
pool tx in the next 60 slots: slot, signer, err, our SOL / token change, pool SOL before -> after (pull check).
Usage: cd /root/ls && set -a && . ~/.shredenv && set +a && PYTHONPATH=/root/ls ~/sv/bin/python -u prev2/trace_trade.py POOL SLOT [WALLET]
SLOT = the trade's sig_slot from nojito-trades.jsonl. WALLET defaults to the dip wallet."""
import sys, os, base64
sys.path.insert(0, "/root/ls")
import sandwich as S
from solders.pubkey import Pubkey
if len(sys.argv) < 3:
    sys.exit(__doc__)
POOL = sys.argv[1]; SLOT = int(sys.argv[2])
ME = sys.argv[3] if len(sys.argv) > 3 else "Cvkayhcitw6oR7syQxHhY1wQJj3JhvjPAZPfCXL8Jnda"
WSOL = "So11111111111111111111111111111111111111112"; LO, HI = SLOT - 12, SLOT + 360
raw = base64.b64decode(S.rpc("getAccountInfo", [POOL, {"encoding": "base64"}])["value"]["data"][0])
k = lambda o: str(Pubkey.from_bytes(raw[o:o + 32]))
base, quote = k(43), k(75)
mint, tv, sv = (quote, k(171), k(139)) if base == WSOL else (base, k(139), k(171))
print("mint", mint, "token vault", tv, "sol vault", sv, flush=True)
def sigs(addr, n=1000):
    out, before = [], None
    while True:
        o = {"limit": n}
        if before: o["before"] = before
        r = S.rpc("getSignaturesForAddress", [addr, o]) or []
        if not r: return out
        out += r; before = r[-1]["signature"]
        if r[-1]["slot"] < LO or len(out) > 5000: return out
def show(s):
    t = S.rpc("getTransaction", [s, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}]) or {}
    m = t.get("meta") or {}; keys = [a["pubkey"] for a in t["transaction"]["message"]["accountKeys"]]
    def tb(which, idx=None, owner=None):
        for b in m.get(which) or []:
            if (idx is not None and b["accountIndex"] == idx) or (owner and b.get("owner") == owner and b["mint"] == mint):
                return int(b["uiTokenAmount"]["amount"])
        return 0
    signer = keys[0]
    me_sol = (m["postBalances"][keys.index(ME)] - m["preBalances"][keys.index(ME)]) / 1e9 if ME in keys else 0
    svi = keys.index(sv) if sv in keys else None
    sol_pre = tb("preTokenBalances", svi) / 1e9 if svi is not None else None
    sol_post = tb("postTokenBalances", svi) / 1e9 if svi is not None else None
    logs = " ".join(l for l in (m.get("logMessages") or []) if "Instruction:" in l or "Error" in l or "failed" in l)[:200]
    print("slot %d %s signer %s err %s  ourSOL %+.4f  ourTok %d->%d  poolSOL %s->%s  %s" % (
        t["slot"], s[:10], signer[:8], m.get("err"), me_sol, tb("preTokenBalances", owner=ME), tb("postTokenBalances", owner=ME),
        sol_pre, sol_post, logs), flush=True)
print("== our wallet txs touching this pool, slots %d..%d" % (LO, HI), flush=True)
for x in reversed(sigs(ME)):
    if LO <= x["slot"] <= HI:
        t = S.rpc("getTransaction", [x["signature"], {"encoding": "json", "maxSupportedTransactionVersion": 0}]) or {}
        ks = t.get("transaction", {}).get("message", {}).get("accountKeys", []) + sum((t.get("meta", {}).get("loadedAddresses", {}).get(z, []) for z in ("writable", "readonly")), [])
        if POOL in ks or mint in ks: show(x["signature"])
print("== everyone in the pool, slots %d..%d (first 60)" % (LO, LO + 60), flush=True)
n = 0
for x in reversed(sigs(sv)):
    if LO <= x["slot"] <= LO + 60 and n < 60:
        show(x["signature"]); n += 1
sys.stdout.flush(); os._exit(0)
