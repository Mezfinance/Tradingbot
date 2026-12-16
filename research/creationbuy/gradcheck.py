"""Check the giant slot-C legs on-chain (12-16, graduation snipe). graddiag/gradsnipe found real-looking migration
pools where a second tx in the creation slot takes ~98% of the tokens for thousands of SOL. This reads the pool's
first transactions straight from Helius (MAIN key from env HELIUS_API_KEY, one getTransactionsForAddress page =
10 credits per pool) and prints, per tx: signature (Solscan link), slot, fee payer, instruction names, every token
balance OWNED BY THE POOL before/after (mint, raw amount, decimals, uiAmount as Helius sent it) and the biggest WSOL
balance changes of any owner. That shows whether the SOL really entered the pool vault, which account paid it, and
whether the flows file's reading (uiAmount) matches the raw amounts.

    python research/creationbuy/gradcheck.py --flows flows-grad.jsonl --suspect 3 > gradcheck.out
    python research/creationbuy/gradcheck.py POOL [POOL ...]
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from tradingbot.data import helius as he  # noqa: E402

WSOL = he.SOL_MINT


def _amt(b):
    u = b.get("uiTokenAmount") or {}
    raw, dec = u.get("amount"), u.get("decimals")
    return raw, dec, u.get("uiAmount"), (int(raw) / 10 ** int(dec) if raw is not None and dec is not None else None)


def show_tx(tx, pool, n):
    meta = tx.get("meta") or {}
    keys = he._keys(tx)
    sig = ((tx.get("transaction") or {}).get("signatures") or ["?"])[0]
    print(f"  tx {n}: slot {tx.get('slot')}  payer {keys[0] if keys else '?'}  err {meta.get('err')}")
    print(f"    https://solscan.io/tx/{sig}")
    print(f"    instructions: {', '.join(he.instructions(tx)[:10])}")
    pre = {(b.get('accountIndex'), b.get('mint')): b for b in meta.get("preTokenBalances") or []}
    post = {(b.get('accountIndex'), b.get('mint')): b for b in meta.get("postTokenBalances") or []}
    rows = []
    for key in sorted(set(pre) | set(post), key=lambda k: (k[0] or 0)):
        b0, b1 = pre.get(key), post.get(key)
        owner = (b1 or b0).get("owner")
        acct = keys[key[0]] if key[0] is not None and key[0] < len(keys) else "?"
        a0 = _amt(b0) if b0 else (None, None, None, 0.0)
        a1 = _amt(b1) if b1 else (None, None, None, 0.0)
        d = (a1[3] or 0.0) - (a0[3] or 0.0)
        rows.append((owner, acct, key[1], a0, a1, d))
    print("    pool-owned token accounts (raw / decimals / uiAmount / amount from raw):")
    for owner, acct, mint, a0, a1, d in rows:
        if owner == pool:
            print(f"      {acct[:12]} mint {(mint or '?')[:10]}  pre {a0[0]}/{a0[1]}/{a0[2]}/{a0[3]}"
                  f"  post {a1[0]}/{a1[1]}/{a1[2]}/{a1[3]}  change {d:+.6g}")
    ws = sorted((r for r in rows if r[2] == WSOL and abs(r[5]) > 1e-9), key=lambda r: -abs(r[5]))[:6]
    if ws:
        print("    biggest WSOL changes (owner, account, change):")
        for owner, acct, mint, a0, a1, d in ws:
            print(f"      {str(owner)[:12]:12s} {acct[:12]}  {d:+.4f}{'  <- POOL' if owner == pool else ''}")
    lp0, lp1 = meta.get("preBalances") or [], meta.get("postBalances") or []
    big = sorted(((keys[i], (lp1[i] - lp0[i]) / 1e9) for i in range(min(len(keys), len(lp0), len(lp1)))),
                 key=lambda x: -abs(x[1]))[:4]
    print("    biggest native SOL (lamport) changes: " + ", ".join(f"{k[:10]} {v:+.3f}" for k, v in big))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pools", nargs="*")
    ap.add_argument("--flows", nargs="+")
    ap.add_argument("--suspect", type=int, default=3, help="with --flows: check the N biggest suspect pools")
    ap.add_argument("--ntx", type=int, default=4)
    a = ap.parse_args(argv)
    pools = list(a.pools)
    if a.flows and not pools:
        import gradsnipe as gs
        ns = argparse.Namespace(seed_lo=50.0, seed_hi=100.0, tok_lo=1.9e8, tok_hi=2.2e8, max_sol_x=5.0)
        sus = []
        for pool, _ts, rows, _sc in gs.load(a.flows):
            kind, info = gs.classify_pool(rows, ns)
            if kind == "suspect":
                sus.append((info["big_sol"] or 0, pool))
        pools = [p for _, p in sorted(sus, reverse=True)[:a.suspect]]
        print(f"{len(sus)} suspect pools; checking {len(pools)}")
    if not pools:
        raise SystemExit("no pools to check")
    key = os.environ.get("HELIUS_API_KEY", "")
    if not key:
        raise SystemExit("HELIUS_API_KEY is not set (main key only)")
    hl = he.Helius(api_key=key)
    for pool in pools:
        txs, _r, ok = hl.history_from_start(pool, 5, 1)
        print(f"\n=== pool {pool}  (https://solscan.io/account/{pool})  fetched {len(txs)} txs ok {ok}")
        for n, tx in enumerate(txs[:a.ntx]):
            show_tx(tx, pool, n)
    print(f"\ncredits used ~{hl.credits_used}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
