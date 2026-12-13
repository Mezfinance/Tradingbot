"""One-off: find which dip trade each leftover bag came from, value it, sell it (dry run unless --apply).
Usage: cd /root/ls && set -a && . ~/.shredenv && set +a && PYTHONPATH=/root/ls ~/sv/bin/python -u prev2/recover_bags.py [--sell MINT --apply]"""
import json, sys, os, time, base64
sys.path.insert(0, "/root/ls")
import probe, sandwich as S
from solders.pubkey import Pubkey
WSOL = "So11111111111111111111111111111111111111112"
TP = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
args = sys.argv[1:]
def multi(keys, enc):
    out = []
    for i in range(0, len(keys), 100):
        out += (S.rpc("getMultipleAccounts", [keys[i:i + 100], {"encoding": enc}]) or {}).get("value") or []
    return out
ex = probe.JitoExecutor()
for _ in range(50):
    if ex.bh.get("v"): break
    time.sleep(0.1)
held = {}
for prog in TP:
    for a in (S.rpc("getTokenAccountsByOwner", [ex.me, {"programId": prog}, {"encoding": "jsonParsed"}]) or {}).get("value") or []:
        i = a["account"]["data"]["parsed"]["info"]; n = int(i["tokenAmount"]["amount"])
        if n > 1000000: held[i["mint"]] = (n, i["tokenAmount"]["decimals"])
trades = {}
for l in open("/root/ls/prev2/nojito-trades.jsonl"):
    try: r = json.loads(l)
    except Exception: continue
    if r.get("pool"): trades.setdefault(r["pool"], []).append(r)
pools = list(trades)
mint_pool = {}
for p, acc in zip(pools, multi(pools, "base64")):
    if not acc: continue
    raw = base64.b64decode(acc["data"][0]); k = lambda o: str(Pubkey.from_bytes(raw[o:o + 32]))
    base, quote = k(43), k(75)
    tok, tv, sv = (quote, k(171), k(139)) if base == WSOL else (base, k(139), k(171))
    mint_pool[tok] = (p, tv, sv)
print("wallet %s  bags (>1 token): %d  trade pools decoded: %d" % (ex.me, len(held), len(mint_pool)))
plan = {}
for m, (n, dec) in held.items():
    if m not in mint_pool:
        print("BAG %s %.3f tokens: not from a logged dip trade (left alone)" % (m, n / 10 ** dec)); continue
    p, tv, sv = mint_pool[m]
    va = multi([tv, sv], "jsonParsed")
    rt = int(va[0]["data"]["parsed"]["info"]["tokenAmount"]["amount"]); rs = int(va[1]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
    est = rs * n / (rt + n) * 0.99
    r = trades[p][-1]
    print("BAG %s %.3f tokens  pool %s  trade ts %s net %s exit %s  pool SOL now %.3f  bag worth ~%.4f SOL"
          % (m, n / 10 ** dec, p, r.get("ts"), r.get("true_net"), r.get("exit_path"), rs / 1e9, est / 1e9))
    plan[m] = (p, n, est)
if "--sell" in args:
    m = args[args.index("--sell") + 1]
    if m not in plan: sys.exit("ABORT: %s is not a dip-trade bag listed above" % m)
    p, n, est = plan[m]
    if est < 0.002e9: sys.exit("ABORT: bag worth < 0.002 SOL, not worth a tx")
    st = ex._fast_state(p)
    min_out = int(est * 0.5)
    print("SELL %d tokens of %s in %s, min_out %.4f SOL (50%% of estimate)  %s" % (n, m, p, min_out / 1e9, "APPLY" if "--apply" in args else "dry run: add --apply"))
    if "--apply" in args:
        rr, rsig = ex._bs(S.sell_ixs(st, ex.me, n, min_out, ex.cu))
        ex._submit(rr, True)
        if getattr(ex, "nojito", False): ex._nj_send(rr, "recover", swqos=False)
        print("sent %s, waiting 20 s" % rsig); time.sleep(20)
        v = (S.rpc("getSignatureStatuses", [[str(rsig)], {"searchTransactionHistory": True}]) or {}).get("value") or [None]
        print("status", v[0]); print("wallet now %.4f SOL" % ((S.rpc("getBalance", [ex.me]) or {}).get("value", 0) / 1e9))
sys.stdout.flush(); os._exit(0)
