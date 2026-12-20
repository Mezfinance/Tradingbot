#!/usr/bin/env python3
"""Who sold into our ride dumps (12-20, Jerome after 3 trail stops, each one 7-10% sell between two reads 2-24 s after
the migration: 'is it like handmade pools, where outside money triggers the dump?').

READ-ONLY. RPC from env RPC (set -a; . ~/.shredenv; set +a), never printed. Per landed ride trade in grad-ride.jsonl
(last --n, or --mint PREFIX): every successful pool tx from the migration slot to our sell + --after-s, in order,
with side, SOL in / out of the pool, the trader and what the trader is:
  US | creator (curve account) | curve holder #rank (net curve tokens at fire time, from the sniper's own
  grad-rts/<curve>.json checkpoint: no history refetch) | pool buyer (bought earlier in this window) |
  NOT ON CURVE (sold tokens it never bought on the curve or in the pool here = got them by transfer: linked wallet).
Then per trade: sell SOL by trader class from the migration to our sell, and in the DUMP (our last peak read ->
our sell slot), and the share of each top-10 holder's bag sold.
Cost: 1 getAccountInfo + getTransactionsForAddress pages (full txs, ~10 credits per 100 txs) per trade.

usage: gradsellers.py [grad-ride.jsonl] [--n 3] [--mint PREFIX] [--after-s 30] [--min-sol 0.05]
"""
import base64
import json
import os
import sys
import time
import urllib.request

WSOL = "So11111111111111111111111111111111111111112"
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
SUPPLY = 1e9


def opt(a, name, default, cast=float):
    return cast(a[a.index(name) + 1]) if name in a and a.index(name) + 1 < len(a) else default


def rpc(method, params):
    url = os.environ.get("RPC")
    if not url:
        raise SystemExit("RPC not set: run  set -a; . ~/.shredenv; set +a  first")
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"Content-Type": "application/json"})
    for i in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                j = json.loads(r.read())
            if j.get("error"):
                raise RuntimeError(str(j["error"])[:120])
            return j.get("result")
        except Exception as e:  # noqa: BLE001
            err = repr(e).replace(url, "<rpc>")[:160]
            time.sleep(1 + 2 * i)
    print("  RPC %s failed: %s" % (method, err))
    return None


def b58enc(raw):
    n = int.from_bytes(raw, "big")
    s = ""
    while n:
        n, r = divmod(n, 58)
        s = B58[r] + s
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + s


def load(path):
    out = []
    with open(path) as fh:
        for ln in fh:
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    return out


def keys_of(tx):
    msg = (tx.get("transaction") or {}).get("message") or {}
    ks = [k.get("pubkey") if isinstance(k, dict) else k for k in msg.get("accountKeys") or []]
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    return ks + list(la.get("writable") or []) + list(la.get("readonly") or [])


def bal(tx, side):
    out = {}
    for b in (tx.get("meta") or {}).get(side) or []:
        u = b.get("uiTokenAmount") or {}
        try:
            v = int(u.get("amount") or 0) / 10 ** int(u.get("decimals") or 0)
        except (TypeError, ValueError):
            v = float(u.get("uiAmount") or 0)
        k = (b.get("owner"), b.get("mint"))
        out[k] = out.get(k, 0.0) + v
    return out


def pool_txs(pool, lo, hi):
    txs, tok = [], None
    for _ in range(40):
        o = {"transactionDetails": "full", "encoding": "jsonParsed", "maxSupportedTransactionVersion": 1,
             "sortOrder": "asc", "limit": 100, "filters": {"slot": {"gte": lo, "lte": hi}, "status": "succeeded"}}
        if tok:
            o["paginationToken"] = tok
        r = rpc("getTransactionsForAddress", [pool, o])
        if r is None:
            break
        txs += r.get("data") or []
        tok = r.get("paginationToken")
        if not tok or not r.get("data"):
            break
    return txs


def swap(tx, pool, mint):
    """(trader, sol: + = into pool (buy) / - = out (sell), tokens to trader) or None."""
    pre, post = bal(tx, "preTokenBalances"), bal(tx, "postTokenBalances")
    dq = post.get((pool, WSOL), 0.0) - pre.get((pool, WSOL), 0.0)
    db = post.get((pool, mint), 0.0) - pre.get((pool, mint), 0.0)
    if abs(dq) < 1e-9 or abs(db) < 1e-9 or dq * db > 0:
        return None
    best, who = 0.0, None
    for k in set(pre) | set(post):
        if k[1] != mint or k[0] == pool:
            continue
        d = post.get(k, 0.0) - pre.get(k, 0.0)
        if d * db < 0 and abs(d) > abs(best):
            best, who = d, k[0]
    return (who or (keys_of(tx) or ["?"])[0]), dq, best


def main(argv):
    a = list(argv)
    path = a[0] if a and not a[0].startswith("--") else "grad-ride.jsonl"
    n, after_s, min_sol = opt(a, "--n", 3, int), opt(a, "--after-s", 30.0), opt(a, "--min-sol", 0.05)
    mpre = opt(a, "--mint", "", str)
    d = os.path.dirname(os.path.abspath(path))
    rows = load(path)
    hold = {r.get("curve"): r for r in rows if r.get("kind") == "garm_ride_hold" and r.get("pool")}
    trades = [r for r in rows if r.get("kind") == "garm_trade" and r.get("ride") and r.get("tokens")
              and not r.get("landed_err") and (r.get("mint") or "").startswith(mpre)]
    tot = {}
    for r in trades[-n:]:
        curve, mint = r.get("curve"), r.get("mint")
        pool = r.get("pool") or (hold.get(curve) or {}).get("pool")
        ms, sell, tp = r.get("mig_seen") or {}, r.get("sell") or {}, r.get("tp") or {}
        mig, sslot = ms.get("slot"), sell.get("sell_slot") or (hold.get(curve) or {}).get("sell_slot")
        print("\n=== %s  %s  exit %s  net %s SOL" % (time.strftime("%H:%M:%S", time.gmtime(r.get("t") or 0)), mint,
                                                    r.get("exit"), r.get("true_net_sol")))
        if not (pool and mig and sslot):
            print("  missing pool / migration slot / sell slot (pool %s mig %s sell %s): skipped" % (pool, mig, sslot))
            continue
        # creator from the curve account (pump BondingCurve: creator pubkey at bytes 49..81)
        creator = None
        acc = rpc("getAccountInfo", [curve, {"encoding": "base64"}]) or {}
        raw = base64.b64decode(((acc.get("value") or {}).get("data") or [""])[0] or b"")
        if len(raw) >= 81:
            creator = b58enc(raw[49:81])
        # curve holders from the sniper's own rts checkpoint
        pos = {}
        hp = os.path.join(d, "grad-rts", curve + ".json")
        if os.path.exists(hp):
            try:
                pos = json.load(open(hp)).get("pos") or {}
            except ValueError:
                pos = {}
        ranked = sorted((w for w, v in pos.items() if v > 1.0), key=lambda w: -pos[w])
        rank = {w: i + 1 for i, w in enumerate(ranked)}
        top10 = sum(pos[w] for w in ranked[:10]) / SUPPLY if ranked else None
        print("  pool %s, migration slot %s, our sell slot %s | creator %s | curve holders %d (rts file %s), top10 %s"
              % (pool, mig, sslot, creator, len(ranked), "found" if pos else "MISSING",
                 "%.1f%%" % (100 * top10) if top10 is not None else "-"))
        # dump window = our last new-peak read -> our sell slot
        pk_slot, pk = None, None
        for t, slot, pct in tp.get("path") or []:
            if pk is None or pct > pk:
                pk, pk_slot = pct, slot
        print("  our hold: peak %s%% at slot %s, exit %s at %s%%" % (pk, pk_slot, tp.get("which"), tp.get("hit_pct")))
        txs = pool_txs(pool, mig - 1, sslot + int(after_s / 0.4) + 1)
        print("  pool txs read: %d (slots %s..%s)" % (len(txs), mig - 1, sslot + int(after_s / 0.4) + 1))
        bt0 = next((t.get("blockTime") for t in txs if t.get("slot", 0) >= mig), None)
        pool_bought, sold = {}, {}
        cls_sum = {}
        print("    %6s %8s %4s %9s  %-44s %s" % ("slot+", "t+s", "side", "SOL", "trader", "what"))
        for tx in txs:
            sw = swap(tx, pool, mint)
            if not sw:
                continue
            who, dq, dtok = sw
            slot = tx.get("slot")
            if who == "9LEnwHyAKRyfWnPEDE9BiYHLEdE8fiWJXgE1UdKKzp9c":
                what = "US"
            elif creator and who == creator:
                what = "CREATOR (holder #%s)" % rank.get(who, "-")
            elif who in rank:
                what = "curve holder #%d (%.2f%% of supply)" % (rank[who], 100 * pos[who] / SUPPLY)
            elif who in pool_bought:
                what = "pool buyer here"
            else:
                what = "new buyer" if dq > 0 else "NOT ON CURVE (tokens by transfer?)"
            if dq > 0:
                pool_bought[who] = pool_bought.get(who, 0.0) + dtok
            cls = what.split(" (")[0].split(" #")[0]
            phase = ("pre-sell" if slot <= sslot else "after our sell")
            in_dump = pk_slot is not None and pk_slot <= slot <= sslot
            for ph in ([phase] + (["DUMP"] if in_dump else [])):
                k = (ph, "buy" if dq > 0 else "sell", cls)
                cls_sum[k] = cls_sum.get(k, 0.0) + abs(dq)
                tot[k] = tot.get(k, 0.0) + abs(dq)
            if dq < 0 and who in rank:
                sold[who] = sold.get(who, 0.0) - dtok
            if abs(dq) >= min_sol or what == "US":
                print("    %6s %8s %4s %+9.3f  %-44s %s%s" % (
                    slot - mig, "%.1f" % (tx["blockTime"] - bt0) if bt0 and tx.get("blockTime") else "-",
                    "BUY" if dq > 0 else "SELL", dq, who, what, "  <- DUMP window" if in_dump else ""))
        for ph in ("pre-sell", "DUMP", "after our sell"):
            for sd in ("sell", "buy"):
                parts = sorted(((c, v) for (p_, s_, c), v in cls_sum.items() if p_ == ph and s_ == sd),
                               key=lambda x: -x[1])
                if parts:
                    print("  %-15s %-4s %7.2f SOL: %s" % (ph, sd, sum(v for _c, v in parts),
                                                       ", ".join("%s %.2f" % cv for cv in parts)))
        if ranked:
            print("  top-10 curve holders, share of bag sold in the window: " + ", ".join(
                "#%d %.0f%%" % (rank[w], 100 * min(sold.get(w, 0.0) / pos[w], 1.0)) for w in ranked[:10]))
    if tot and len(trades[-n:]) > 1:
        print("\n== ALL %d trades" % len(trades[-n:]))
        for ph in ("pre-sell", "DUMP", "after our sell"):
            for sd in ("sell", "buy"):
                parts = sorted(((c, v) for (p_, s_, c), v in tot.items() if p_ == ph and s_ == sd), key=lambda x: -x[1])
                if parts:
                    print("  %-15s %-4s %7.2f SOL: %s" % (ph, sd, sum(v for _c, v in parts),
                                                       ", ".join("%s %.2f" % cv for cv in parts)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
