#!/usr/bin/env python3
"""12-17 Jerome (ride trade 93KwZ3ew lost -0.44 SOL on a 120 s hold): read one ride trade's pool on chain from the
migration to our sell. Read-only. Run from /root/ls/prev2 (imports grad_arm / grad_probe beside it):

    cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; ~/sv/bin/python -u ridepool.py grad-ride.jsonl 93KwZ3ew [MAX_PAGES 200] [MIN_PRINT_SOL 3]

Prints: the raw garm_ride_after / garm_shred_mig rows (why the after row was empty), the pool, every pool tx between
the migration and our sell (Helius getTransactionsForAddress, full, ~10 credits per 100 txs) with the bag value
after each (our tokens sold into that tx's post reserves + pool boost, constant product, BEFORE pool fees), the
value at the migration / +30 / +60 / +90 / +120 s / our sell, and who took SOL out of the pool (net per payer)."""
import json
import sys

import grad_arm as ga
import grad_probe as gp


def main(path, prefix, max_pages=200, min_print=3.0, step=5):
    rows = []
    for line in open(path):
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    curves = {r.get("curve") for r in rows if (r.get("mint") or "").startswith(prefix)}
    mine = [r for r in rows if r.get("curve") in curves and str(r.get("kind", "")).startswith("garm_")]
    mint = next((r["mint"] for r in mine if r.get("mint")), None)
    trade = next((r for r in mine if r.get("kind") == "garm_trade" and r.get("ride")), None)
    for r in mine:
        if r.get("kind") in ("garm_ride_after", "garm_shred_mig", "garm_ride_hold"):
            print("ROW", json.dumps(r, default=str)[:1500])
    if not trade or not mint:
        print("no ride garm_trade row / mint for", prefix)
        return
    p = gp.GradProbe.from_env(start=False)
    rpc, me = p.rpc, p.b.me
    sell = trade.get("sell") or {}
    sig = sell.get("sell_sig")
    stx = rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                       "commitment": "confirmed"}]) if sig else None
    pool = next((r.get("pool") for r in mine if r.get("kind") == "garm_shred_mig" and r.get("pool")), None) \
        or (ga._sell_pool(stx, mint, me) if stx else None)
    if not pool:
        print("pool unknown")
        return
    mig_slot = (trade.get("mig_seen") or {}).get("slot")
    bt_lo = rpc("getBlockTime", [mig_slot]) if mig_slot else None
    bt_hi = (stx or {}).get("blockTime")
    tokens = int(trade.get("tokens") or 0)
    vq = ga.gc_pool_virtual_quote(p.account(pool, "confirmed")) or 0
    print("mint %s pool %s tokens %s boost %.4f SOL | mig slot %s bt %s | sell slot %s bt %s (%s s after mig) | "
          "bal before %.4f after %.4f net %+.4f" % (
              mint, pool, tokens, vq / 1e9, mig_slot, bt_lo, (stx or {}).get("slot"), bt_hi,
              (bt_hi - bt_lo) if bt_hi and bt_lo else "?", (trade.get("bal_before") or 0) / 1e9,
              (trade.get("bal_after") or 0) / 1e9, trade.get("true_net_sol") or 0))
    if not bt_lo or not bt_hi:
        print("missing block times")
        return
    def val_at(tx):
        v = ga._tx_pool_view(tx, pool, mint)
        if v.get("b1") is None or v.get("q1") is None:
            return None, None
        return (v["q1"] + vq) * tokens / (v["b1"] + tokens) / 1e9, v["q1"] / 1e9
    print("bag value by time (newest pool tx with reserves at or before each mark; cp with boost, before fees):")
    for m in range(0, int(bt_hi - bt_lo) + step, step):
        res = rpc("getTransactionsForAddress", [pool, {
            "transactionDetails": "full", "sortOrder": "desc", "limit": 25, "encoding": "json",
            "maxSupportedTransactionVersion": 1,
            "filters": {"blockTime": {"lte": int(bt_lo) + m}, "status": "succeeded"}}]) or {}
        got = None
        for x in res.get("data") or []:
            val, q = val_at(x)
            if val is not None:
                got = (x.get("slot"), val, q)
                break
        print("  +%3ss  %s" % (m, "slot %s  pool quote %8.3f  bag value %.4f SOL" % (got[0], got[2], got[1])
                                if got else "no reserve tx in the newest 25"))
    flows, n, nread, tok, pages = {}, 0, 0, None, 0
    print("pool txs from the migration to our sell, trades >= %.1f SOL listed:" % min_print)
    while pages < max_pages:
        q = {"transactionDetails": "full", "sortOrder": "asc", "limit": 100, "encoding": "json",
             "maxSupportedTransactionVersion": 1,
             "filters": {"blockTime": {"gte": int(bt_lo) - 2, "lte": int(bt_hi) + 2}, "status": "succeeded"}}
        if tok:
            q["paginationToken"] = tok
        res = rpc("getTransactionsForAddress", [pool, q]) or {}
        pages += 1
        data = res.get("data") or []
        nread += len(data)
        for x in data:      # streamed per page (a busy pool has ~10k+ txs in 2 min)
            if (x.get("meta") or {}).get("err"):
                continue
            v = ga._tx_pool_view(x, pool, mint)
            if v.get("b1") is None or v.get("q1") is None:
                continue
            keys = ((x.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
            payer = keys[0] if keys else "?"
            payer = payer.get("pubkey") if isinstance(payer, dict) else payer
            d_sol = ((v["q1"] or 0) - (v["q0"] or 0)) / 1e9
            val = (v["q1"] + vq) * tokens / (v["b1"] + tokens) / 1e9 if tokens else 0.0
            t = (x.get("blockTime") or bt_lo) - bt_lo
            n += 1
            f = flows.setdefault(payer, [0.0, 0])
            f[0] += d_sol
            f[1] += 1
            tag = " OURS" if (x.get("transaction") or {}).get("signatures", [None])[0] == sig else ""
            if abs(d_sol) >= min_print or tag:
                print("  +%3ss slot %s %-10s %+9.3f SOL  pool quote %8.3f  bag value %.4f SOL%s" % (
                    t, x.get("slot"), payer[:10], d_sol, v["q1"] / 1e9, val, tag))
        tok = res.get("paginationToken")
        if not tok or not data:
            break
    print("pool txs read %d (%d pages%s)" % (nread, pages, ", MORE NOT READ: flows below are partial" if tok else ", complete"))
    print("net SOL into the pool per payer (negative = took SOL out), top 12 out:")
    for payer, (s, c) in sorted(flows.items(), key=lambda kv: kv[1][0])[:12]:
        print("  %-44s %+9.3f SOL  %d txs%s" % (payer, s, c, "  (us)" if payer == me else ""))
    print("pool txs with reserves %d, payers %d, net in %+.3f SOL" % (n, len(flows), sum(f[0] for f in flows.values())))


if __name__ == "__main__":
    a = sys.argv
    main(a[1], a[2], int(a[3]) if len(a) > 3 else 200, float(a[4]) if len(a) > 4 else 3.0)
