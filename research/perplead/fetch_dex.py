"""On-chain swaps of a meme's main Solana pools over a time window, for the perp-lead study.

Read only. Stdlib only (macOS python3.9 is fine). Uses Helius getTransactionsForAddress (100 full txs per call,
10 credits per call). Main Helius key only (never the backup), read from the HELIUS_API_KEY env variable so it
never shows on a command line.

    read -s HELIUS_API_KEY && export HELIUS_API_KEY
    python3 research/perplead/fetch_dex.py --universe universe.json --coins WIF,POPCAT --top 2 \
        --start 2026-12-02T00:00 --hours 6 --max-credits 20000 --outdir dex

Per pool it finds the vault owner (the account that holds both the meme and the quote token in nearly every tx:
the pool itself for Orca / Meteora, the program authority for Raydium) and writes one line per successful tx
that changed the pool's balances:
    [slot, blockTime, pos, sig, payer, d_meme, d_quote, vault_meme_after, vault_quote_after]
d_* are the pool's balance changes (d_quote > 0 and d_meme < 0 = someone bought the meme). pos is the order
the tx came back in (slot order, then in-slot order). Output: <outdir>/<COIN>-<pool>.jsonl.gz plus a .meta.json.
"""
import argparse
import calendar
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

RPC = "https://mainnet.helius-rpc.com/?api-key="
QUOTES = {"So11111111111111111111111111111111111111112": "SOL",
          "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
          "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT"}
CREDITS_PER_CALL = 10


class Rpc:
    def __init__(self, key, max_credits):
        self.url, self.max_credits, self.credits, self.status_filter = RPC + key, max_credits, 0, True

    def page(self, address, gte, lt, token):
        filters = {"blockTime": {"gte": gte, "lt": lt}}
        if self.status_filter:
            filters["status"] = "succeeded"
        opts = {"transactionDetails": "full", "sortOrder": "asc", "limit": 100, "encoding": "json",
                "maxSupportedTransactionVersion": 1, "filters": filters}
        if token:
            opts["paginationToken"] = token
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTransactionsForAddress",
                           "params": [address, opts]}).encode()
        for attempt in range(6):
            if self.credits + CREDITS_PER_CALL > self.max_credits:
                raise SystemExit(f"credit cap {self.max_credits} reached")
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
            self.credits += CREDITS_PER_CALL
            if res.get("error"):
                msg = str(res["error"]).lower()
                if self.status_filter and ("status" in msg or "filter" in msg):  # API without the status filter: drop it, skip failed txs ourselves
                    print(f"  status filter refused ({res['error']}); filtering failed txs locally", file=sys.stderr)
                    self.status_filter = False
                    return self.page(address, gte, lt, token)
                raise SystemExit(f"RPC error: {res['error']}")
            return res.get("result") or {}
        raise SystemExit("gave up after retries")


def keys_of(tx):
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = [k if isinstance(k, str) else k.get("pubkey") for k in msg.get("accountKeys") or []]
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    return keys + list(la.get("writable") or []) + list(la.get("readonly") or [])


def balances(meta, side):
    out = {}
    for b in meta.get(side) or []:
        if b.get("owner"):
            amt = float((b.get("uiTokenAmount") or {}).get("uiAmountString") or
                        (b.get("uiTokenAmount") or {}).get("uiAmount") or 0)
            k = (b["owner"], b["mint"])
            out[k] = out.get(k, 0.0) + amt
    return out


def detect_vault(txs, mint):
    """(owner, quote mint): the owner that holds both the meme and a quote token in the most txs."""
    c = Counter()
    for tx in txs:
        meta = tx.get("meta") or {}
        held = balances(meta, "postTokenBalances")
        owners_meme = {o for (o, m) in held if m == mint}
        for (o, m) in held:
            if m in QUOTES and o in owners_meme:
                c[(o, m)] += 1
    return c.most_common(1)[0][0] if c else (None, None)


def to_ts(s):
    return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M"))


def fetch_pool(rpc, coin, mint, pool, gte, lt, outdir):
    path = os.path.join(outdir, f"{coin}-{pool[:8]}.jsonl.gz")
    owner = quote = None
    buf, n_tx, n_rows, n_failed, pos, token, t0 = [], 0, 0, 0, 0, None, time.time()
    with gzip.open(path + ".part", "wt") as f:
        while True:
            res = rpc.page(pool, gte, lt, token)
            page = res.get("data") or []
            token = res.get("paginationToken")
            n_tx += len(page)
            if owner is None:
                buf += page
                if len(buf) >= 200 or not token or not page:
                    owner, quote = detect_vault(buf, mint)
                    if owner is None:
                        print(f"  {coin} {pool}: no vault owner found in {len(buf)} txs, skipped")
                        break
                    print(f"  {coin} {pool}: vault owner {owner} quote {QUOTES[quote]}")
                    page, buf = buf, []
                else:
                    continue
            for tx in page:
                meta = tx.get("meta") or {}
                pos += 1
                if meta.get("err"):
                    n_failed += 1
                    continue
                pre, post = balances(meta, "preTokenBalances"), balances(meta, "postTokenBalances")
                dm = post.get((owner, mint), 0.0) - pre.get((owner, mint), 0.0)
                dq = post.get((owner, quote), 0.0) - pre.get((owner, quote), 0.0)
                if dm == 0 and dq == 0:
                    continue
                k = keys_of(tx)
                sig = ((tx.get("transaction") or {}).get("signatures") or [""])[0]
                f.write(json.dumps([tx.get("slot"), tx.get("blockTime"), pos, sig, k[0] if k else None,
                                    round(dm, 6), round(dq, 9), post.get((owner, mint)), post.get((owner, quote))])
                        + "\n")
                n_rows += 1
            if n_tx and n_tx % 5000 < 100:
                last = page[-1].get("blockTime") if page else gte
                print(f"  {coin} {pool[:8]}: {n_tx} txs, {n_rows} pool changes, at "
                      f"{time.strftime('%H:%M', time.gmtime(last))}, credits {rpc.credits}", flush=True)
            if not token or not page:
                break
    os.replace(path + ".part", path)
    meta = {"coin": coin, "mint": mint, "pool": pool, "vault_owner": owner, "quote": QUOTES.get(quote),
            "quote_mint": quote, "from": gte, "to": lt, "txs": n_tx, "rows": n_rows, "failed_seen": n_failed,
            "secs": round(time.time() - t0)}
    with open(path[:-len(".jsonl.gz")] + ".meta.json", "w") as f:
        json.dump(meta, f)
    print(f"  {coin} {pool[:8]}: DONE {n_tx} txs, {n_rows} pool changes -> {path}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="universe.json")
    ap.add_argument("--coins", required=True, help="comma list, e.g. WIF,POPCAT")
    ap.add_argument("--top", type=int, default=2, help="top N pools per coin by 24 h volume")
    ap.add_argument("--pools", default="", help="explicit COIN:pool,COIN:pool instead of --universe")
    ap.add_argument("--start", required=True, help="UTC, e.g. 2026-12-02T00:00")
    ap.add_argument("--hours", type=float, default=6)
    ap.add_argument("--max-credits", type=int, default=20000)
    ap.add_argument("--outdir", default="dex")
    a = ap.parse_args()
    key = os.environ.get("HELIUS_API_KEY", "")
    if not key:
        raise SystemExit("set HELIUS_API_KEY in the environment (read -s HELIUS_API_KEY && export HELIUS_API_KEY)")
    os.makedirs(a.outdir, exist_ok=True)
    uni = json.load(open(a.universe))["coins"] if os.path.exists(a.universe) else {}
    jobs = []
    if a.pools:
        for item in a.pools.split(","):
            coin, pool = item.split(":")
            jobs.append((coin, uni[coin]["mint"], pool))
    else:
        for coin in a.coins.split(","):
            for p in uni[coin]["pools"][:a.top]:
                jobs.append((coin, uni[coin]["mint"], p["pool"]))
    gte = to_ts(a.start)
    lt = int(gte + a.hours * 3600)
    rpc = Rpc(key, a.max_credits)
    print(f"{len(jobs)} pools, {a.start} + {a.hours} h, credit cap {a.max_credits}")
    for coin, mint, pool in jobs:
        fetch_pool(rpc, coin, mint, pool, gte, lt, a.outdir)
    print(f"credits used: {rpc.credits}")


if __name__ == "__main__":
    main()
