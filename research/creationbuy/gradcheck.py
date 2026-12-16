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

12-16 --sample N (Jerome / coordinator: quantify across the 1,700 migrations): a hash-ordered fair sample of real
migrations from --flows; per pool one history page (10 credits) + getBlock only when the first buy is a separate
wallet in slot C (1 credit). Rows saved to --out as it goes (rerun resumes). Summary: who takes the first buy
behind the migration (same wallet as the cranker / co-signer of the migration tx / separate wallet; block gap and
tips), first-buy size, behind-migration and behind-the-first-buy hold-4 gross per class (from the flows file),
top crankers / buyers / pairs, separate buyers that also crank elsewhere.

    python gradcheck.py --flows flows-grad2.jsonl --sample 200 --out grsample.jsonl > grsample.out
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


def tx_info(tx, pool):
    """Same summary as show_tx, without printing."""
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        return show_tx(tx, pool, 0)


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


def _stats(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return "n 0"
    import statistics
    return f"n {len(xs):4d}  mean {100 * statistics.mean(xs):+7.1f}%  median {100 * statistics.median(xs):+7.1f}%"


def sample_rows(flows, n, out, hl, do_block=True):
    import hashlib
    import json
    import gradsnipe as gs
    ns = argparse.Namespace(seed_lo=50.0, seed_hi=100.0, tok_lo=1.9e8, tok_hi=2.2e8, max_sol_x=5.0)
    pools = []
    for pool, _ts, rows, _sc in gs.load(flows):
        kind, info = gs.classify_pool(rows, ns)
        if kind == "ok":
            pools.append((hashlib.md5(pool.encode()).hexdigest(), pool, rows, info))
    pools.sort()
    pools = pools[:n]
    done = {}
    if os.path.exists(out):
        for line in open(out):
            try:
                r = json.loads(line)
                done[r["pool"]] = r
            except ValueError:
                pass
    print(f"{len(pools)} real migrations in the sample, {len(done)} already saved in {out}", flush=True)
    for j, (_h, pool, rows, info) in enumerate(pools):
        if pool in done:
            continue
        ci, C = info["ci"], info["C"]
        k1 = next((i for i in range(ci + 1, len(rows)) if gs._ok(rows[i]) and (rows[i][gs._SOLD] or 0) > 0), None)
        rec = {"pool": pool, "C": C, "first_sol": rows[k1][gs._SOLD] if k1 is not None else None,
               "first_slot": (rows[k1][gs._SLOT] - C) if k1 is not None else None}
        t = gs.trade(rows, ci, C + 3, False)
        rec["g_mig"] = t[0] if t else None
        t = gs.trade(rows, k1, C + 3, False) if k1 is not None and rows[k1][gs._SLOT] == C else None
        rec["g_first"] = t[0] if t else None
        txs, _r, ok = hl.history_from_start(pool, 5, 1)
        infos = [tx_info(tx, pool) for tx in txs[:12]]
        okx = [x for x in infos if not x["err"]]
        mig = next((x for x in okx if x["tok"] > 1e8 and x["sol"] > 10), None)
        big = None
        if mig:
            big = next((x for x in okx[okx.index(mig) + 1:] if x["sol"] > 1e-3 and x["tok"] < 0), None)
        rec["ok"] = bool(ok and mig)
        if mig:
            rec.update(cranker=mig["payer"], mig_signers=mig["signers"], mig_tip=mig["tip"])
        if mig and big:
            shared = sorted(set(mig["signers"]) & set(big["signers"]))
            cls = ("same wallet" if big["payer"] == mig["payer"] else "co-signer" if shared else "separate")
            rec.update(buyer=big["payer"], buy_sol=big["sol"], buy_tip=big["tip"], cls=cls,
                       same_slot=big["slot"] == mig["slot"], gap=None)
            if do_block and cls == "separate" and big["slot"] == mig["slot"]:
                res = hl._rpc("getBlock", [mig["slot"], {"encoding": "json", "transactionDetails": "signatures",
                                                         "rewards": False, "maxSupportedTransactionVersion": 1}], 1)
                sigs = (res or {}).get("signatures") or []
                if mig["sig"] in sigs and big["sig"] in sigs:
                    rec["gap"] = sigs.index(big["sig"]) - sigs.index(mig["sig"]) - 1
        with open(out, "a") as f:
            f.write(json.dumps(rec) + "\n")
        done[pool] = rec
        if (j + 1) % 20 == 0:
            print(f"  {j + 1}/{len(pools)}  credits ~{hl.credits_used}", flush=True)
    return [done[p] for _h, p, _r, _i in pools if p in done]


def sample_report(recs):
    import collections
    import statistics
    ok = [r for r in recs if r.get("ok")]
    print(f"\n=== FIRST BUY BEHIND THE MIGRATION ({len(ok)} pools read on chain of {len(recs)})")
    print("  class = who sends the first buy: same wallet as the migration cranker / co-signer of the migration tx /"
          " separate wallet; g_mig = buy right behind the migration, g_first = buy right behind that first buy"
          " (hold 4, gross, from the flows file)")
    groups = collections.defaultdict(list)
    for r in ok:
        c = r.get("cls") or "no buy"
        if c == "separate":
            c += " gap 0" if r.get("gap") == 0 else " gap>0" if (r.get("gap") or 0) > 0 else \
                " next slot+" if not r.get("same_slot") else " gap ?"
        groups[c].append(r)
    for c in sorted(groups, key=lambda k: -len(groups[k])):
        g = groups[c]
        big = [r for r in g if (r.get("buy_sol") or 0) >= 10]
        sol = [r["buy_sol"] for r in g if r.get("buy_sol")]
        tips = [r.get("buy_tip") or 0 for r in g]
        print(f"  {c:20s} {len(g):4d} ({100 * len(g) / max(1, len(ok)):4.1f}%)  first buy >= 10 SOL {len(big):4d}"
              f"  median buy {statistics.median(sol) if sol else 0:7.2f} SOL  tipped {sum(t > 0 for t in tips):4d}")
        print(f"      behind migration   {_stats([r.get('g_mig') for r in g])}")
        print(f"      behind first buy   {_stats([r.get('g_first') for r in g])}")
    for lbl, key in (("crankers", "cranker"), ("first buyers", "buyer")):
        cnt = collections.Counter(r.get(key) for r in ok if r.get(key))
        print(f"\n  top {lbl}: " + ", ".join(f"{k[:8]} {v}" for k, v in cnt.most_common(10)))
    pairs = collections.Counter((r["cranker"][:8], r["buyer"][:8], r["cls"]) for r in ok if r.get("buyer"))
    print("  top cranker -> buyer pairs: " + ", ".join(f"{a}->{b} ({c}) {v}" for (a, b, c), v in pairs.most_common(10)))
    crank = {r["cranker"] for r in ok if r.get("cranker")}
    sep = collections.Counter(r["buyer"] for r in ok if r.get("cls") == "separate")
    both = {b: v for b, v in sep.items() if b in crank}
    print(f"  separate first buyers {len(sep)} wallets, {len(both)} of them also crank a migration in the sample: "
          + ", ".join(f"{k[:8]} {v}" for k, v in sorted(both.items(), key=lambda x: -x[1])[:10]))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pools", nargs="*")
    ap.add_argument("--flows", nargs="+")
    ap.add_argument("--suspect", type=int, default=3, help="with --flows: check the N biggest suspect pools")
    ap.add_argument("--ntx", type=int, default=4)
    ap.add_argument("--no-block", action="store_true", help="skip the getBlock position read (1 credit/pool)")
    ap.add_argument("--sample", type=int, default=0, help="with --flows: fair sample of N real migrations, summary")
    ap.add_argument("--out", default="grsample.jsonl", help="--sample rows (resumes)")
    a = ap.parse_args(argv)
    pools = list(a.pools)
    if a.sample:
        if not a.flows:
            raise SystemExit("--sample needs --flows")
        key = os.environ.get("HELIUS_API_KEY", "")
        if not key:
            raise SystemExit("HELIUS_API_KEY is not set (main key only)")
        hl = he.Helius(api_key=key)
        sample_report(sample_rows(a.flows, a.sample, a.out, hl, not a.no_block))
        print(f"\ncredits used this run ~{hl.credits_used}")
        return 0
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
