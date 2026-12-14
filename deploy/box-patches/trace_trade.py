"""Trace one dip trade on-chain (read-only, 12-12): our wallet's txs on the pool around the trade, then every
pool tx in the next 60 slots: slot, signer, err, our SOL / token change, pool SOL before -> after (pull check).
Usage: cd /root/ls && set -a && . ~/.shredenv && set +a && PYTHONPATH=/root/ls ~/sv/bin/python -u prev2/trace_trade.py POOL SLOT [WALLET]
SLOT = the trade's sig_slot from nojito-trades.jsonl. WALLET defaults to the dip wallet."""
import sys, os, base64, json, urllib.request
sys.path.insert(0, "/root/ls")
import sandwich as S
from solders.pubkey import Pubkey
if len(sys.argv) < 3:
    sys.exit(__doc__)
POOL = sys.argv[1]; SLOT = int(sys.argv[2])
ME = sys.argv[3] if len(sys.argv) > 3 else "Cvkayhcitw6oR7syQxHhY1wQJj3JhvjPAZPfCXL8Jnda"
def rpc(method, params):
    """S.rpc first; on an error or empty reply retry once straight over HTTP (12-14: one bad tx crashed the trace)."""
    try:
        r = S.rpc(method, params)
        if r is not None:
            return r
    except Exception as e:
        print("  (S.rpc %s: %s)" % (method, str(e)[:120]), flush=True)
    url = os.environ.get("RPC") or getattr(S, "RPC", None) or getattr(S, "RPC_URL", None)
    if not url:
        return None
    try:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as h:
            rep = json.load(h)
        if rep.get("error"):
            print("  (rpc %s: %s)" % (method, str(rep["error"].get("message"))[:120]), flush=True)
        return rep.get("result")
    except Exception as e:
        print("  (http rpc %s: %s)" % (method, str(e)[:120]), flush=True)
        return None
WSOL = "So11111111111111111111111111111111111111112"; LO, HI = SLOT - 12, SLOT + 360
PLO, PHI = SLOT - 2, SLOT + 14  # pool window centred on the trade (12-14)
raw = base64.b64decode(rpc("getAccountInfo", [POOL, {"encoding": "base64"}])["value"]["data"][0])
k = lambda o: str(Pubkey.from_bytes(raw[o:o + 32]))
base, quote = k(43), k(75)
mint, tv, sv = (quote, k(171), k(139)) if base == WSOL else (base, k(139), k(171))
print("mint", mint, "token vault", tv, "sol vault", sv, flush=True)
def sigs(addr, n=1000):
    out, before = [], None
    while True:
        o = {"limit": n}
        if before: o["before"] = before
        r = rpc("getSignaturesForAddress", [addr, o]) or []
        if not r: return out
        out += r; before = r[-1]["signature"]
        if r[-1]["slot"] < LO or len(out) > 5000: return out
def show(s):
    try:
        _show(s)
    except Exception as e:
        print("slot ? %s  (could not decode: %s)" % (s[:10], str(e)[:120]), flush=True)
def _show(s):
    t = rpc("getTransaction", [s, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}]) or {}
    if not t.get("transaction"):
        print("slot ? %s  (no tx body returned)" % s[:10], flush=True); return
    m = t.get("meta") or {}
    keys = [a["pubkey"] if isinstance(a, dict) else a for a in (t["transaction"].get("message") or {}).get("accountKeys") or []]
    def tb(which, idx=None, owner=None):
        for b in m.get(which) or []:
            if (idx is not None and b["accountIndex"] == idx) or (owner and b.get("owner") == owner and b["mint"] == mint):
                return int(b["uiTokenAmount"]["amount"])
        return 0
    signer = keys[0] if keys else "?"
    pb, qb = m.get("postBalances") or [], m.get("preBalances") or []
    i = keys.index(ME) if ME in keys else -1
    me_sol = (pb[i] - qb[i]) / 1e9 if 0 <= i < min(len(pb), len(qb)) else 0
    svi = keys.index(sv) if sv in keys else None
    sol_pre = tb("preTokenBalances", svi) / 1e9 if svi is not None else None
    sol_post = tb("postTokenBalances", svi) / 1e9 if svi is not None else None
    logs = " ".join(l for l in (m.get("logMessages") or []) if "Instruction:" in l or "Error" in l or "failed" in l)[:200]
    print("slot %d %s signer %s err %s  ourSOL %+.4f  ourTok %d->%d  poolSOL %s->%s  %s" % (
        t.get("slot", -1), s[:10], signer[:8], m.get("err"), me_sol, tb("preTokenBalances", owner=ME), tb("postTokenBalances", owner=ME),
        sol_pre, sol_post, logs), flush=True)
print("== our wallet txs touching this pool, slots %d..%d" % (LO, HI), flush=True)
for x in reversed(sigs(ME)):
    if LO <= x["slot"] <= HI:
        t = rpc("getTransaction", [x["signature"], {"encoding": "json", "maxSupportedTransactionVersion": 0}]) or {}
        ks = list(((t.get("transaction") or {}).get("message") or {}).get("accountKeys") or [])
        la = (t.get("meta") or {}).get("loadedAddresses") or {}
        ks += list(la.get("writable") or []) + list(la.get("readonly") or [])
        if POOL in ks or mint in ks: show(x["signature"])
print("== everyone in the pool, slots %d..%d (first 80)" % (PLO, PHI), flush=True)
n = 0
for x in reversed(sigs(sv)):
    if PLO <= x["slot"] <= PHI and n < 80:
        show(x["signature"]); n += 1
sys.stdout.flush(); os._exit(0)
