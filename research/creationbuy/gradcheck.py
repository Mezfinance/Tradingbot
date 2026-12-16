"""Check the giant slot-C legs on-chain (12-16, graduation snipe). graddiag/gradsnipe found real-looking migration
pools where a second tx in the creation slot takes ~98% of the tokens for thousands of SOL. This reads the pool's
first transactions straight from Helius (MAIN key from env HELIUS_API_KEY, one getTransactionsForAddress page =
10 credits per pool) and prints, per tx: signature (Solscan link), slot, fee payer, instruction names, every token
balance OWNED BY THE POOL before/after (mint, raw amount, decimals, uiAmount as Helius sent it) and the biggest WSOL
balance changes of any owner. That shows whether the SOL really entered the pool vault, which account paid it, and
whether the flows file's reading (uiAmount) matches the raw amounts.

    python research/creationbuy/gradcheck.py --flows flows-grad.jsonl --suspect 3 > gradcheck.out
    python research/creationbuy/gradcheck.py POOL [POOL ...]

12-16 bundle check (Jerome's jump-check: the first row after the migration is a big fixed-size buy): per pool also
prints signers, fee, Jito tip, top-level programs, then migration tx vs first buy: same tx, shared signers, cp
ratio, and both txs' positions in slot C's block (getBlock signatures, 1 credit; --no-block skips it).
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
    raw_keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    signers = [k["pubkey"] for k in raw_keys if isinstance(k, dict) and k.get("signer")]
    lp0, lp1 = meta.get("preBalances") or [], meta.get("postBalances") or []
    tip = sum(lp1[i] - lp0[i] for i, k in enumerate(keys)
              if k in he.JITO_TIP_ACCOUNTS and i < len(lp0) and i < len(lp1)) / 1e9
    progs = []
    for line in meta.get("logMessages") or []:
        if line.endswith(" invoke [1]"):
            pg = line.split()[1]
            if pg not in progs:
                progs.append(pg)
    print(f"  tx {n}: slot {tx.get('slot')}  payer {keys[0] if keys else '?'}  err {meta.get('err')}")
    print(f"    https://solscan.io/tx/{sig}")
    print(f"    signers: {', '.join(signers) or '?'}")
    print(f"    fee {(meta.get('fee') or 0) / 1e9:.6f} SOL  jito tip {tip:.6f} SOL")
    print(f"    top-level programs: {', '.join(progs[:8])}")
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
    pool_sol = sum(r[5] for r in rows if r[0] == pool and r[2] == WSOL)
    pool_tok = sum(r[5] for r in rows if r[0] == pool and r[2] != WSOL)
    return {"sig": sig, "slot": tx.get("slot"), "payer": keys[0] if keys else None, "signers": signers,
            "tip": tip, "sol": pool_sol, "tok": pool_tok, "err": meta.get("err")}


def bundle_check(hl, pool, infos, do_block=True):
    """Migration tx vs the first big buy behind it: same tx? same signer? Jito tip? position in the block."""
    ok = [x for x in infos if not x["err"]]
    mig = next((x for x in ok if x["tok"] > 1e8 and x["sol"] > 10), None)
    if mig is None:
        print("  VERDICT: no migration add found in the first txs")
        return
    after = ok[ok.index(mig) + 1:]
    big = next((x for x in after if x["sol"] > 1 and x["tok"] < 0), None)
    print(f"  migration {mig['sig'][:16]} slot {mig['slot']} payer {str(mig['payer'])[:12]}"
          f" pool +{mig['sol']:.4f} SOL / {mig['tok']:+.4g} tok")
    if big is None:
        print("  VERDICT: no buy after the migration in the first txs")
        return
    x0, y0 = mig["sol"], mig["tok"]
    cp = y0 - x0 * y0 / (x0 + big["sol"])
    print(f"  first buy {big['sig'][:16]} slot {big['slot']} payer {str(big['payer'])[:12]}"
          f" +{big['sol']:.4f} SOL / {big['tok']:+.4g} tok  cp ratio {-big['tok'] / cp:.3f}  tip {big['tip']:.6f}")
    shared = sorted(set(mig["signers"]) & set(big["signers"]))
    print(f"  same tx: {big['sig'] == mig['sig']}  same slot: {big['slot'] == mig['slot']}"
          f"  shared signers: {', '.join(s[:12] for s in shared) or 'none'}")
    if do_block and big["slot"] == mig["slot"]:
        res = hl._rpc("getBlock", [mig["slot"], {"encoding": "json", "transactionDetails": "signatures",
                                                 "rewards": False, "maxSupportedTransactionVersion": 1}], 1)
        sigs = (res or {}).get("signatures") or []
        if mig["sig"] in sigs and big["sig"] in sigs:
            i, j = sigs.index(mig["sig"]), sigs.index(big["sig"])
            print(f"  block position: migration #{i}, buy #{j} of {len(sigs)} (gap {j - i - 1} txs between)")
        else:
            print(f"  block position: not found (getBlock returned {len(sigs)} signatures)")
    print("  read: same tx or shared signer = part of the migration flow (no front-run); adjacent with a Jito tip"
          " = a bundle someone sends right behind the migration (a race we would join)")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pools", nargs="*")
    ap.add_argument("--flows", nargs="+")
    ap.add_argument("--suspect", type=int, default=3, help="with --flows: check the N biggest suspect pools")
    ap.add_argument("--ntx", type=int, default=4)
    ap.add_argument("--no-block", action="store_true", help="skip the getBlock position read (1 credit/pool)")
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
        infos = [show_tx(tx, pool, n) for n, tx in enumerate(txs[:a.ntx])]
        bundle_check(hl, pool, infos, not a.no_block)
    print(f"\ncredits used ~{hl.credits_used}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
