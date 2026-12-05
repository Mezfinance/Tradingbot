"""Is "retail" really retail, or the operator's fresh wallets? (12-05, Jerome: "is it possible that what we think of
as retail is really just the operators running retail wallets".) Runs on Fly next to watch.db, MAIN Helius key from
the HELIUS_API_KEY environment variable (never on the command line, never the backup key), capped credits.

Sample: flows-cache (watch_flurry) pools with at least one retail buy >= --trade-usd (retail = one-off payer: <= 2 txs
in the pool, <= 2 pools in the cache, as counterparty.py / retail_preview.py), in a stable hash order so a credit cap
leaves an even sample; up to --per-pool such buyers per pool. Per buyer (~21 credits):
  * first transaction (getTransactionsForAddress asc, 1 tx, 10 credits): wallet birth time and FUNDER (the account
    whose SOL fell most while the wallet's rose; the fee payer if it created the wallet)
  * prior activity (signatures before the pool's creation, newest first, up to 100, 10 credits)
  * token accounts held now (getTokenAccountsByOwner, 1 credit)
Pool side, free where cached: the creator (watch_creators) and the pool's operator (top payer by SOL in the cache), and
their funders (watch_wallets, else 10 credits each).

Prints the share of $25+ retail buyers that are
  * funded by the pool's operator / creator / their funders, or by any other payer in the same pool
  * sharing a funder with another retail buyer in the same pool (a cluster)
  * funded by a hub (funds retail in >= --hub-pools sampled pools: an exchange hot wallet or a big farm; hubs are
    NOT counted as operator / cluster links, and the top funders are listed with whether they also fund operators)
  * funded by a wallet that funds retail in 3..hub-1 sampled pools (a farm)
  * fresh: born < 1 h before the buy, < 5 prior txs, <= 1 token account
and the share left that looks real, the same split for pools that were LP-pulled vs not, and writes every buyer's
record to --out (jsonl) so retail_preview can be rerun with "real" retail only.

    nohup nice -n 19 python retail_origin.py --db /data/watch.db --max-credits 15000 > retail_origin.out 2>&1 &
"""
import argparse
import bisect
import hashlib
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict

RPC = "https://mainnet.helius-rpc.com/?api-key="
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"


class CreditCap(Exception):
    pass


class Rpc:
    def __init__(self, key, max_credits):
        self.url, self.max_credits, self.credits = RPC + key, max_credits, 0

    def call(self, method, params, credits):
        if self.credits + credits > self.max_credits:
            raise CreditCap()
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        for attempt in range(6):
            req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    res = json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code == 429 or e.code >= 500:
                    time.sleep(min(30, 2 ** attempt))
                    continue
                raise SystemExit(f"HTTP {e.code}: {e.read()[:300]!r}")
            except Exception as exc:  # noqa: BLE001
                print(f"  retry after {exc}", file=sys.stderr)
                time.sleep(min(30, 2 ** attempt))
                continue
            self.credits += credits
            if res.get("error"):
                print(f"  {method} error: {res['error']}", file=sys.stderr)
                return None
            return res.get("result")
        return None


def keys_of(tx):
    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    return [k["pubkey"] if isinstance(k, dict) else k for k in keys]


def funder_of(tx, wallet):
    keys, meta = keys_of(tx), tx.get("meta") or {}
    pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
    deltas = {k: post[i] - pre[i] for i, k in enumerate(keys) if i < len(pre) and i < len(post)}
    if deltas.get(wallet, 0) <= 0:
        return keys[0] if keys and keys[0] != wallet else None
    senders = [(d, k) for k, d in deltas.items() if k != wallet and d < 0]
    return min(senders)[1] if senders else None


def origin(rpc, wallet):
    res = rpc.call("getTransactionsForAddress",
                   [wallet, {"transactionDetails": "full", "sortOrder": "asc", "limit": 1, "encoding": "jsonParsed",
                             "maxSupportedTransactionVersion": 1}], 10)
    data = (res or {}).get("data") or []
    if not data:
        return None, None
    return data[0].get("blockTime"), funder_of(data[0], wallet)


def prior_count(rpc, wallet, before_ts):
    res = rpc.call("getTransactionsForAddress",
                   [wallet, {"transactionDetails": "signatures", "sortOrder": "desc", "limit": 100,
                             "filters": {"blockTime": {"lt": int(before_ts)}}}], 10)
    return None if res is None else len(res.get("data") or [])


def token_accounts(rpc, wallet):
    res = rpc.call("getTokenAccountsByOwner", [wallet, {"programId": TOKEN_PROGRAM}, {"encoding": "jsonParsed"}], 1)
    if res is None:
        return None
    n = 0
    for a in res.get("value") or []:
        try:
            if float(a["account"]["data"]["parsed"]["info"]["tokenAmount"]["uiAmount"] or 0) > 0:
                n += 1
        except (KeyError, TypeError, ValueError):
            continue
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--max-credits", type=int, default=15000)
    ap.add_argument("--trade-usd", type=float, default=25)
    ap.add_argument("--per-pool", type=int, default=6)
    ap.add_argument("--trig-s", type=float, default=180)
    ap.add_argument("--hub-pools", type=int, default=10, help="a funder of retail in >= this many pools = hub")
    ap.add_argument("--out", default="/data/tenx/retail_origin.jsonl")
    a = ap.parse_args()
    key = os.environ.get("HELIUS_API_KEY", "")
    if not key:
        raise SystemExit("HELIUS_API_KEY is not set (main key only)")
    rpc = Rpc(key, a.max_credits)
    c = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)

    flurry = {}
    for p, d in c.execute("SELECT pool, data FROM watch_flurry"):
        try:
            r = json.loads(d)
        except Exception:
            continue
        txs = (r.get("rec") or r).get("txs") or []
        if txs and not str(r.get("token_mint") or "").endswith("pump"):
            flurry[p] = txs
    live = {p: (ct, pt) for p, ct, pt in c.execute("SELECT pool, create_ts, pulled_ts FROM watch_launch_live "
                                                   "WHERE create_ts IS NOT NULL")}
    creators = {p: cr for p, cr in c.execute("SELECT pool, creator FROM watch_creators WHERE creator IS NOT NULL")}
    cached = {w: (ft, fu) for w, ft, fu in c.execute("SELECT wallet, first_ts, funder FROM watch_wallets")}
    mk = sorted((ts, v) for ts, v in c.execute("SELECT ts, sol_usd FROM watch_market WHERE sol_usd > 0"))

    def sol_usd(ts):
        if not mk:
            return 150.0
        return mk[min(bisect.bisect_left(mk, (ts,)), len(mk) - 1)][1]

    pools_of = defaultdict(set)
    for pool, txs in flurry.items():
        for t in txs:
            if len(t) > 4 and t[2]:
                pools_of[t[2]].add(pool)
    sample = []   # (pool, operator, payers, [(wallet, t, sol)])
    for pool, txs in flurry.items():
        if pool not in live:
            continue
        n, vol = Counter(), Counter()
        for t in txs:
            if len(t) > 4 and t[2] and t[4] is not None:
                n[t[2]] += 1
                vol[t[2]] += abs(t[4])
        if not vol:
            continue
        px = sol_usd(live[pool][0])
        buys = {}
        for t in txs:
            if len(t) < 5 or not t[2] or t[4] is None or t[0] is None or t[0] > a.trig_s:
                continue
            if n[t[2]] <= 2 and len(pools_of[t[2]]) <= 2 and t[4] * px >= a.trade_usd and t[2] not in buys:
                buys[t[2]] = (t[0], t[4])
        if buys:
            sample.append((pool, vol.most_common(1)[0][0], set(vol), [(w, *v) for w, v in buys.items()][:a.per_pool]))
    sample.sort(key=lambda s: hashlib.sha1(f"rorigin:{s[0]}".encode()).hexdigest())
    print(f"pools with >= 1 retail buy >= ${a.trade_usd:g} by {a.trig_s:.0f} s: {len(sample)}; credit cap {a.max_credits}",
          flush=True)

    def funder_cached(w):
        if not w:
            return None
        if w in cached:
            return cached[w][1]
        ft, fu = origin(rpc, w)
        cached[w] = (ft, fu)
        return fu

    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    recs, done_pools = [], 0
    try:
        for pool, op, payers, buys in sample:
            ct, pt = live[pool]
            cr = creators.get(pool)
            op_f, cr_f = funder_cached(op), funder_cached(cr)
            pool_recs = []
            for w, t, sol in buys:
                ft, fu = cached[w] if w in cached else origin(rpc, w)
                cached[w] = (ft, fu)
                prior = prior_count(rpc, w, ct)
                toks = token_accounts(rpc, w)
                pool_recs.append({"pool": pool, "wallet": w, "buy_sol": sol, "buy_t": t, "create_ts": ct,
                                  "pulled": pt is not None, "first_ts": ft, "funder": fu, "prior_txs": prior,
                                  "token_accts": toks, "operator": op, "creator": cr, "op_funder": op_f,
                                  "cr_funder": cr_f})
                pool_recs[-1]["_payer_link"] = bool(fu and fu in payers and fu != w)
            recs += pool_recs
            done_pools += 1
            if done_pools % 20 == 0:
                print(f"  pools {done_pools}, buyers {len(recs)}, credits {rpc.credits}", flush=True)
    except CreditCap:
        print(f"credit cap reached after {done_pools} pools", flush=True)

    # cross-pool funder counts (farms / exchanges)
    fund_pools = defaultdict(set)
    for r in recs:
        if r["funder"]:
            fund_pools[r["funder"]].add(r["pool"])
    op_funders = {r["op_funder"] for r in recs if r["op_funder"]} | {r["cr_funder"] for r in recs if r["cr_funder"]}
    by_pool_funder = Counter((r["pool"], r["funder"]) for r in recs if r["funder"])
    hubs = {f for f, ps in fund_pools.items() if len(ps) >= a.hub_pools}   # exchanges or big farms: not a link
    for r in recs:
        fu = r["funder"]
        r["hub"] = fu in hubs
        direct = bool(fu and fu in {r["operator"], r["creator"]})   # the operator itself funded it: always a link
        payer = r.pop("_payer_link")                                  # funder traded in this pool: always a link
        if fu in hubs:
            fu = None                                                 # shared exchange funding is not a link
        r["link_operator"] = direct or bool(fu and fu in {r["op_funder"], r["cr_funder"]})
        r["link_pool_payer"] = payer
        r["cluster"] = bool(fu and by_pool_funder[(r["pool"], fu)] >= 2)
        r["farm"] = bool(fu and len(fund_pools[fu]) >= 3)   # 3..hub_pools-1 pools
        buy_ts = r["create_ts"] + (r["buy_t"] or 0)
        age = (buy_ts - r["first_ts"]) if r["first_ts"] else None
        r["age_s"] = age
        r["fresh"] = bool(age is not None and age < 3600 and (r["prior_txs"] or 0) < 5 and (r["token_accts"] or 0) <= 1)
        r["looks_real"] = not (r["link_operator"] or r["link_pool_payer"] or r["cluster"] or r["farm"] or r["fresh"])
    with open(a.out, "w") as fh:
        for r in recs:
            fh.write(json.dumps(r) + "\n")

    def share(rs, k):
        return f"{100*sum(r[k] for r in rs)/max(len(rs),1):5.1f}%"

    n = len(recs)
    print(f"\n$25+ retail buyers traced: {n} in {done_pools} pools; credits used {rpc.credits}")
    print("  funded by the pool's operator / creator / their funders:  " + share(recs, "link_operator"))
    print("  funded by another payer in the same pool:                 " + share(recs, "link_pool_payer"))
    print("  share a funder with another retail buyer in the pool:     " + share(recs, "cluster"))
    print(f"  funded by a hub (funds retail in >= {a.hub_pools} pools: exchange or big farm): " + share(recs, "hub"))
    print(f"  funder funds retail in 3-{a.hub_pools-1} sampled pools (farm):         " + share(recs, "farm"))
    print("  fresh (born < 1 h before buy, < 5 prior txs, <= 1 token): " + share(recs, "fresh"))
    print("  LOOKS REAL (no operator/pool-payer/cluster/farm/fresh):  " + share(recs, "looks_real"))
    ages = [r["age_s"] for r in recs if r["age_s"] is not None]
    if ages:
        buckets = Counter("< 10 min" if x < 600 else "< 1 h" if x < 3600 else "< 1 day" if x < 86400 else
                          "< 30 days" if x < 30 * 86400 else ">= 30 days" for x in ages)
        print("  wallet age at buy: " + ", ".join(f"{k} {100*v/len(ages):.0f}%" for k, v in
                                              sorted(buckets.items(), key=lambda kv: ["< 10 min", "< 1 h", "< 1 day",
                                                                                      "< 30 days", ">= 30 days"].index(kv[0]))))
    pr = [r["prior_txs"] for r in recs if r["prior_txs"] is not None]
    if pr:
        b = Counter("0" if x == 0 else "1-9" if x < 10 else "10-99" if x < 100 else "100+" for x in pr)
        print("  txs before the pool existed: " + ", ".join(f"{k} {100*b[k]/len(pr):.0f}%" for k in ("0", "1-9", "10-99", "100+")))
    for lab, grp in (("pools later LP-pulled", [r for r in recs if r["pulled"]]),
                     ("pools not pulled", [r for r in recs if not r["pulled"]])):
        print(f"  {lab:22} n {len(grp):4d}: operator-linked {share(grp, 'link_operator')}, cluster {share(grp, 'cluster')}, "
              f"fresh {share(grp, 'fresh')}, looks real {share(grp, 'looks_real')}")
    real_pools = {r["pool"] for r in recs if r["looks_real"]}
    print(f"  pools with >= 1 real-looking $25+ retail buyer: {len(real_pools)} of {done_pools}")
    print("\n  top funders: pools touched, also funds an operator/creator?")
    for fu, ps in sorted(fund_pools.items(), key=lambda kv: -len(kv[1]))[:10]:
        print(f"    {fu[:8]}  {len(ps):4d} pools  {'YES' if fu in op_funders else 'no'}")
    print(f"\nrecords: {a.out}")


if __name__ == "__main__":
    main()
