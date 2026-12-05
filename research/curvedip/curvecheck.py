"""Why does fetch_curve skip curves as 'fewer than 3 trades before completion'? (12-05) Read only, ~11 credits/curve.

For --n curves from skipped.jsonl with that reason: the curve account now (real token, real SOL, complete flag), then
the first page of its first dip window, printing per tx the time into the window, every token account of the mint
(owner, pre -> post) and what fetch_curve.tx_raw reads (ATA pre/post vs the 206.9M completion line, lamports).

    python curvecheck.py --db /data/watch.db --flows /data/curvedip/flows --n 2 > check.out 2>&1
"""
import argparse
import base64
import json
import os
import sqlite3
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_curve as fc  # noqa: E402
ff = fc.ff


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--flows", default="/data/curvedip/flows")
    ap.add_argument("--n", type=int, default=2)
    a = ap.parse_args()
    reasons, bad = {}, []
    with open(os.path.join(a.flows, "skipped.jsonl")) as fh:
        for line in fh:
            d = json.loads(line)
            reasons[d["reason"].split(" (")[0]] = reasons.get(d["reason"].split(" (")[0], 0) + 1
            if d["reason"].startswith("fewer than 3 trades before completion"):
                bad.append(d["pool"])
    written = 0
    p = os.path.join(a.flows, "flows-curve-real.jsonl")
    if os.path.exists(p):
        written = sum(1 for _ in open(p))
    print(f"written {written}; skipped by reason: {reasons}")
    key = os.environ.get("HELIUS_API_KEY") or sys.exit("HELIUS_API_KEY not set")
    rpc = ff.Rpc(key, 400)
    db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=60)
    sel = {p["pool"]: p for p in ff.select_pools(db, ["pump-fun"], 60, 0.0, 600, 600)}
    for pool in bad[:a.n]:
        p = sel.get(pool)
        if not p:
            print(f"\n{pool}: not in selection"); continue
        gte, lt = p["windows"][0]
        print(f"\n=== {pool} mint {p['mint']} created {time.strftime('%m-%d %H:%M', time.gmtime(p['create_ts']))} "
              f"windows {len(p['windows'])}, first {time.strftime('%m-%d %H:%M:%S', time.gmtime(gte))} "
              f"(+{(gte - p['create_ts'])/60:.0f} min after creation)")
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                           "params": [pool, {"encoding": "base64"}]}).encode()
        import urllib.request
        with urllib.request.urlopen(urllib.request.Request(ff.RPC + key, data=body,
                                    headers={"Content-Type": "application/json"}), timeout=60) as r:
            acc = (json.loads(r.read()).get("result") or {}).get("value")
        if acc:
            d = base64.b64decode(acc["data"][0])
            u = struct.unpack_from("<5Q", d, 8)
            print(f"curve now: owner {acc['owner'][:8]} vtok {u[0]/1e6:,.0f} vsol {u[1]/1e9:.2f} real_tok {u[2]/1e6:,.0f} "
                  f"real_sol {u[3]/1e9:.2f} complete {d[48] if len(d) > 48 else '?'}")
        res = rpc.page(pool, gte, lt, None)
        txs = res.get("data") or []
        print(f"first page: {len(txs)} txs, more pages {bool(res.get('paginationToken'))}")
        shown = 0
        for tx in txs:
            rows = {k: v for k, v in ff.token_rows(tx).items() if v[0] == p["mint"]}
            r = fc.tx_raw(tx, pool, p["mint"], p["create_ts"])
            if shown < 12:
                print(f"- +{(tx.get('blockTime') or 0) - gte:5.0f}s slot {tx.get('slot')} err {bool((tx.get('meta') or {}).get('err'))}"
                      f" raw {None if not r else (round(r['a0']), round(r['a1']), r['lam'])}")
                for acct, (m, owner, pre, post) in rows.items():
                    print(f"     {acct[:8]} owner {str(owner)[:8]}{' (=curve)' if owner == pool else ''} {pre:,.0f} -> {post:,.0f}")
                shown += 1
        raws = [r for r in (fc.tx_raw(t, pool, p["mint"], p["create_ts"]) for t in txs) if r]
        v, _, st = fc.build(sorted(raws, key=lambda r: r["slot"] or 0))
        print(f"tx_raw rows {len(raws)}, kept before completion {len(v)}, stats {st}  (completion line {fc.RESERVE_UI:,.0f})")
    print(f"\ncheck done, credits {rpc.credits}")


if __name__ == "__main__":
    main()
