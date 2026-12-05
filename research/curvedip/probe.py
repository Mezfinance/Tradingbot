"""Pump.fun bonding-curve probe (12-05, Jerome: test the dip rule on pump.fun curves). Read only, stdlib, ~30 credits.

Before writing the curve-trade parser, look at real data instead of assuming the layout:
  1. picks --n watch.db pools with dex 'pump-fun' that have a 5-min candle falling 20%+ (the dip candidates),
  2. getAccountInfo on each pool address (1 credit): owner program, data length, and the first six u64 after the
     8-byte discriminator (expected on a pump.fun bonding curve: virtual token, virtual SOL, real token, real SOL,
     total supply; then a 'complete' flag) plus the account's lamports,
  3. one getTransactionsForAddress page (100 full txs, 10 credits) inside the pool's first dip window, and per tx:
     the pool account's lamport change, token balance changes of accounts owned by the pool, the fee payer's SOL
     change, top-level / inner program ids, and the first inner-instruction data prefix of the pump program (the
     trade event, if it is emitted as a self-CPI).
Raw page saved to <outdir>/probe-raw-<pool>.json for a later offline check. Main key from HELIUS_API_KEY only.

    python probe.py --db /data/watch.db --outdir /data/curvedip --n 2 > probe.out 2>&1
"""
import argparse
import base64
import json
import os
import sqlite3
import struct
import sys
import time
import urllib.request

RPC = "https://mainnet.helius-rpc.com/?api-key="


def rpc(url, method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                res = json.loads(r.read())
            if res.get("error"):
                raise SystemExit("RPC error %s: %s" % (method, res["error"]))
            return res.get("result")
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            print("  retry %s after %r" % (method, exc), file=sys.stderr)
            time.sleep(2 ** attempt)
    raise SystemExit("gave up on " + method)


def keys_of(tx):
    msg = tx["transaction"]["message"]
    keys = [k if isinstance(k, str) else k.get("pubkey") for k in msg["accountKeys"]]
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    return keys + list(la.get("writable") or []) + list(la.get("readonly") or [])


def first_dip_window(ohlcv):
    for c in ohlcv:
        ts, o, lo = c[0], c[1], c[3]
        if o and lo and o > 0 and 1 - lo / o >= 0.2:
            return ts - 60, ts + 360
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--outdir", default="/data/curvedip")
    ap.add_argument("--n", type=int, default=2)
    ap.add_argument("--days", type=float, default=30)
    a = ap.parse_args()
    key = os.environ.get("HELIUS_API_KEY")
    if not key:
        raise SystemExit("HELIUS_API_KEY (main key) is not set")
    url = RPC + key
    os.makedirs(a.outdir, exist_ok=True)
    db = sqlite3.connect("file:%s?mode=ro" % a.db, uri=True, timeout=60)
    for lab, sql in (("pump-fun pools", "SELECT COUNT(*), MIN(created_ts), MAX(created_ts) FROM watch_pools WHERE dex='pump-fun'"),
                     ("  with candles", "SELECT COUNT(*), MIN(created_ts), MAX(created_ts) FROM watch_pools WHERE dex='pump-fun' "
                                        "AND ohlcv IS NOT NULL AND ohlcv != '[]'")):
        n, lo, hi = db.execute(sql).fetchone()
        fmt = lambda t: time.strftime("%Y-%m-%d %H:%M", time.gmtime(t)) if t else "-"
        print("%s in watch.db: %d, created %s .. %s UTC" % (lab, n, fmt(lo), fmt(hi)))
    rows = db.execute("SELECT pool, mint, created_ts, ohlcv FROM watch_pools WHERE dex='pump-fun' AND created_ts >= ? "
                      "AND ohlcv IS NOT NULL AND ohlcv != '[]' ORDER BY created_ts DESC",
                      (time.time() - a.days * 86400,)).fetchall()
    picked = []
    for pool, mint, cts, ohlcv in rows:
        if len(picked) >= a.n:
            break
        w = first_dip_window(json.loads(ohlcv))
        if w:
            picked.append((pool, mint, cts, w))
    print("pump-fun pools with candles in %g d: %d; probing %d" % (a.days, len(rows), len(picked)))
    for pool, mint, cts, (t0, t1) in picked:
        print("\n=== pool %s  mint %s  created %s  window %s..%s UTC" % (
            pool, mint, time.strftime("%m-%d %H:%M", time.gmtime(cts)),
            time.strftime("%m-%d %H:%M:%S", time.gmtime(t0)), time.strftime("%H:%M:%S", time.gmtime(t1))))
        acc = (rpc(url, "getAccountInfo", [pool, {"encoding": "base64"}]) or {}).get("value")
        if not acc:
            print("account: none (closed?)")
        else:
            data = base64.b64decode(acc["data"][0])
            print("account: owner %s  lamports %d  data %d bytes  discriminator %s" % (
                acc["owner"], acc["lamports"], len(data), data[:8].hex()))
            if len(data) >= 8 + 6 * 8:
                u = struct.unpack_from("<6Q", data, 8)
                print("  u64[0..5] after disc: %s" % (list(u),))
                print("  byte 48 (complete?): %s" % (data[48] if len(data) > 48 else None))
        opts = {"transactionDetails": "full", "sortOrder": "asc", "limit": 100, "encoding": "json",
                "maxSupportedTransactionVersion": 1,
                "filters": {"blockTime": {"gte": int(t0), "lt": int(t1)}, "status": "succeeded"}}
        res = rpc(url, "getTransactionsForAddress", [pool, opts]) or {}
        txs = res.get("data") or []
        with open(os.path.join(a.outdir, "probe-raw-%s.json" % pool[:8]), "w") as fh:
            json.dump(res, fh)
        print("txs in window page: %d (more pages: %s)" % (len(txs), bool(res.get("paginationToken"))))
        for tx in txs[:6]:
            keys = keys_of(tx)
            meta = tx.get("meta") or {}
            pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
            pi = keys.index(pool) if pool in keys else None
            dl = (post[pi] - pre[pi]) if pi is not None and pi < len(post) else None
            payer_d = (post[0] - pre[0]) if post else None
            tb = {}
            for side, lst in (("pre", meta.get("preTokenBalances") or []), ("post", meta.get("postTokenBalances") or [])):
                for b in lst:
                    if b.get("owner") == pool:
                        tb.setdefault(b.get("mint"), {})[side] = int((b.get("uiTokenAmount") or {}).get("amount") or 0)
            tdelta = {m[:6]: v.get("post", 0) - v.get("pre", 0) for m, v in tb.items()}
            tpost = {m[:6]: v.get("post") for m, v in tb.items()}
            msg = tx["transaction"]["message"]
            top = sorted({keys[ix["programIdIndex"]] for ix in msg.get("instructions") or []
                          if ix.get("programIdIndex") is not None and ix["programIdIndex"] < len(keys)})
            inner_prog, ev = set(), None
            for grp in meta.get("innerInstructions") or []:
                for ix in grp.get("instructions") or []:
                    pid = keys[ix["programIdIndex"]] if ix.get("programIdIndex", 10**9) < len(keys) else "?"
                    inner_prog.add(pid)
                    if ev is None and acc and pid == acc.get("owner") and ix.get("data"):
                        ev = ix["data"][:24]
            print("- slot %s sig %s.. pool lamports %+d  pool token delta %s post %s  payer %+d" % (
                tx.get("slot"), (tx["transaction"].get("signatures") or ["?"])[0][:10], dl or 0, tdelta, tpost,
                payer_d or 0))
            print("    top programs %s" % ([p[:6] for p in top],))
            print("    inner programs %s  first pump inner data %s" % (sorted(p[:6] for p in inner_prog), ev))
    print("\nprobe done")


if __name__ == "__main__":
    main()
