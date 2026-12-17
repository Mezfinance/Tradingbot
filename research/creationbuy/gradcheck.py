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

12-16 --holds OUT (Jerome: the big first buyers hold past the 180 s flows window): per big first buyer in the
--timing rows, its token account's own history to --span-h (24) after the buy: real sells, transfers out and the
wallet's SOL change -> sold-out P&L, still-holding P&L at the last trade price. ~11-31 credits per buyer.

    python gradcheck.py --holds grholds.jsonl --timing-rows grtiming.jsonl > grholds.out

12-16 --baseline OUT (Jerome: worth racing the crank?): per --timing row the pool's reserves after the migration
(E0), after the first buy (E1) and at +5/+20/+60 min; prices a 5/20/50 SOL buy sold at once, all pools and per
first-buy class (same wallet = the cranker chose to buy itself). ~32 credits per pool.

    python gradcheck.py --baseline grbase.jsonl --timing-rows grtiming.jsonl > grbase.out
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


PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
MIGRATE_DISC = {"9beae792ec9ea21e": 3, "bbcb121fceedfe29": 4}  # discriminator -> bonding_curve account index
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58decode(s):
    n = 0
    for c in s:
        n = n * 58 + _B58.index(c)
    out = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + out


def bonding_curve_of(tx):
    """The bonding curve account of a pump.fun migrate / migrate_v2 top-level instruction (IDL account order)."""
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = he._keys(tx)
    for ix in msg.get("instructions") or []:
        pid = ix.get("programId") or (keys[ix["programIdIndex"]] if "programIdIndex" in ix else None)
        if pid != PUMP:
            continue
        try:
            disc = b58decode(ix.get("data") or "")[:8].hex()
        except ValueError:
            continue
        if disc in MIGRATE_DISC:
            accs = ix.get("accounts") or []
            accs = [a if isinstance(a, str) else keys[a] for a in accs]
            i = MIGRATE_DISC[disc]
            return accs[i] if i < len(accs) else None
    return None


def exits_report(flows, recs, min_buy=10.0):
    """FREE (flows file only): what each big first buyer behind a migration does with its bag inside the window.
    Realised = SOL its sells took out - SOL its buys put in; the rest of the bag is marked by selling it into the
    pool's last reserves (constant product, 1% fee) = what it could still get."""
    import collections
    import statistics
    import gradsnipe as gs
    want = {r["pool"]: r for r in recs if r.get("ok") and r.get("buyer") and (r.get("buy_sol") or 0) >= min_buy}
    out = []
    for pool, _ts, rows, _sc in gs.load(flows):
        r = want.get(pool)
        if r is None:
            continue
        C = r["C"]

        def _swap(x):  # buy = SOL in + tokens out; sell = tokens in + SOL out. LP adds (both in) and the
            sd, td = x[gs._SOLD] or 0, x[gs._TOKD] or 0  # migration seed are not swaps.
            return (sd > 0 and td < 0) or (sd < 0 and td > 0)
        mine = [x for x in rows if gs._ok(x) and x[gs._PAYER] == r["buyer"] and _swap(x)]
        if not mine:
            continue
        buys = [x for x in mine if x[gs._SOLD] > 0]
        sells = [x for x in mine if x[gs._SOLD] < 0]
        sol_in = sum(x[gs._SOLD] for x in buys)
        sol_out = -sum(x[gs._SOLD] for x in sells)
        got = -sum(x[gs._TOKD] for x in buys)
        bag = max(0.0, got - sum(x[gs._TOKD] for x in sells))
        last = next((x for x in reversed(rows) if gs._ok(x) and x[gs._SOLA] and x[gs._TOKA]), None)
        mark = mark_px = 0.0
        if bag > 0 and last is not None:
            X, Y = last[gs._SOLA], last[gs._TOKA]
            mark = 0.99 * X * bag / (Y + bag)  # whole bag sold at once into the last reserves
            mark_px = 0.99 * X * bag / Y       # at the last price, no impact (upper bound)
        first_sell = (sells[0][gs._SLOT] - C) if sells else None
        last_slot = (rows[-1][gs._SLOT] - C) if rows else None
        out.append(dict(pool=pool, cls=r.get("cls"), gap=r.get("gap"), buyer=r["buyer"], sol_in=sol_in,
                        sol_out=sol_out, mark=mark, mark_px=mark_px, bag_left=bag / max(1e-9, got),
                        real=sol_out - sol_in, total=sol_out + mark - sol_in,
                        total_px=sol_out + mark_px - sol_in, first_sell=first_sell,
                        n_sells=len(sells), window=last_slot))
    print(f"\n=== BIG FIRST BUYERS' OWN P&L (first buy >= {min_buy:g} SOL, {len(out)} pools; flows window only)")
    print("  swaps only (the migration seed / LP adds of a cranker that also buys are left out); realised = sells -"
          " buys; total = realised + rest of the bag sold at once into the last reserves (1% fee, with impact);"
          " 'no impact' = rest of the bag at the last price. Window = the first ~180 s of the pool only.")
    for c in sorted({o["cls"] for o in out}):
        g = [o for o in out if o["cls"] == c]
        fs = [o["first_sell"] for o in g if o["first_sell"] is not None]
        tot = [o["total"] for o in g]
        pct = [o["total"] / o["sol_in"] for o in g if o["sol_in"] > 0]
        print(f"  {c:12s} n {len(g):3d}  SOL in median {statistics.median([o['sol_in'] for o in g]):7.2f}"
              f"  total P&L mean {statistics.mean(tot):+8.3f} SOL median {statistics.median(tot):+8.3f}"
              f"  as % of buy mean {100 * statistics.mean(pct):+6.1f}% median {100 * statistics.median(pct):+6.1f}%"
              f"  win {100 * sum(t > 0 for t in tot) / len(tot):3.0f}%")
        tpx = [o["total_px"] / o["sol_in"] for o in g if o["sol_in"] > 0]
        full = [o["real"] / o["sol_in"] for o in g if o["sol_in"] > 0 and o["bag_left"] < 0.02]
        print(f"      bag at the last price, no impact: mean {100 * statistics.mean(tpx):+6.1f}%"
              f" median {100 * statistics.median(tpx):+6.1f}%   fully sold in window n {len(full)}"
              + (f" realised mean {100 * statistics.mean(full):+6.1f}% median {100 * statistics.median(full):+6.1f}%"
                 if full else ""))
        print(f"      sold any in window {len(fs):3d}/{len(g)}  first sell slot after C median "
              f"{statistics.median(fs) if fs else '-'}  p25 {sorted(fs)[len(fs) // 4] if fs else '-'}"
              f"  bag left at window end median {100 * statistics.median([o['bag_left'] for o in g]):5.1f}%"
              f"  realised median {statistics.median([o['real'] for o in g]):+8.3f}")
    byw = collections.defaultdict(list)
    for o in out:
        byw[o["buyer"]].append(o["total"])
    print("  top buyer wallets (pools, total P&L SOL): " + ", ".join(
        f"{w[:8]} {len(v)} {sum(v):+.1f}" for w, v in sorted(byw.items(), key=lambda x: -len(x[1]))[:10]))
    worst = sorted(out, key=lambda o: o["total"])[:5]
    print("  worst 5: " + ", ".join(f"{o['pool'][:8]} {o['total']:+.1f}" for o in worst))
    return out


def timing_rows(recs, out, hl, n_failed=4, jito=False):
    """ON CHAIN per sampled pool: the tx that completed the bonding curve (last successful sig on the curve before
    the migration), its slot vs the migration slot, its payer vs the cranker / big buyer, failed migrate attempts
    on the curve in between (= rival crankers) and their payers, slot leaders of both slots, Jito bundle ids of
    the migration and the first buy (bundles.jito.wtf, optional). Resumes from `out`."""
    import json
    import time
    import urllib.request
    done = {}
    if os.path.exists(out):
        for line in open(out):
            try:
                x = json.loads(line)
                done[x["pool"]] = x
            except ValueError:
                pass
    todo = [r for r in recs if r.get("ok") and r["pool"] not in done]
    print(f"{len(todo)} pools to read, {len(done)} saved in {out}", flush=True)

    def gtx(sig):
        return hl._rpc("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}], 1)

    def bundle(sig):
        if not jito:
            return None
        try:
            req = urllib.request.Request(f"https://bundles.jito.wtf/api/v1/bundles/transaction/{sig}",
                                         headers={"User-Agent": "research-client"})
            with urllib.request.urlopen(req, timeout=10) as f:
                d = json.loads(f.read() or b"null")
            time.sleep(1.0)
            if isinstance(d, list) and d:
                return d[0].get("bundle_id")
            return None
        except Exception as e:  # noqa: BLE001
            return f"err {type(e).__name__}"

    for j, r in enumerate(todo):
        rec = {"pool": r["pool"], "cls": r.get("cls"), "gap": r.get("gap"), "cranker": r.get("cranker"),
               "buyer": r.get("buyer"), "buy_sol": r.get("buy_sol")}
        txs, _r, _ok = hl.history_from_start(r["pool"], 5, 1)
        infos = [(tx, tx_info(tx, r["pool"])) for tx in txs[:12]]
        okx = [(t, x) for t, x in infos if not x["err"]]
        mig = next(((t, x) for t, x in okx if x["tok"] > 1e8 and x["sol"] > 10), None)
        if mig is None:
            rec["why"] = "no migration"
        else:
            mtx, mx = mig
            rest = okx[okx.index(mig) + 1:]
            big = next((x for t, x in rest if x["sol"] > 1e-3 and x["tok"] < 0), None)
            rec.update(mig_sig=mx["sig"], mig_slot=mx["slot"], big_sig=big["sig"] if big else None)
            bc = bonding_curve_of(mtx)
            rec["curve"] = bc
            if bc:
                sigs = hl._rpc("getSignaturesForAddress", [bc, {"before": mx["sig"], "limit": 40}], 1) or []
                fails = [s for s in sigs if s.get("err")]
                good = next((s for s in sigs if not s.get("err")), None)
                rec["n_failed_before"] = len(fails)
                rec["failed_slots"] = [s.get("slot") for s in fails[:10]]
                fp = []
                for s in fails[:n_failed]:
                    t = gtx(s["signature"])
                    k = he._keys(t) if t else []
                    fp.append(k[0] if k else None)
                rec["failed_payers"] = fp
                if good:
                    t = gtx(good["signature"])
                    k = he._keys(t) if t else []
                    rec.update(done_sig=good["signature"], done_slot=good.get("slot"),
                               done_payer=k[0] if k else None,
                               done_ix=he.instructions(t)[:4] if t else None,
                               lag=mx["slot"] - (good.get("slot") or mx["slot"]))
                    s0 = min(good.get("slot") or mx["slot"], mx["slot"])
                    ld = hl._rpc("getSlotLeaders", [s0, mx["slot"] - s0 + 1], 1) or []
                    rec["leaders"] = [x[:8] for x in ld]
            rec["mig_bundle"] = bundle(mx["sig"])
            rec["big_bundle"] = bundle(big["sig"]) if big else None
        with open(out, "a") as f:
            f.write(json.dumps(rec) + "\n")
        done[r["pool"]] = rec
        if (j + 1) % 20 == 0:
            print(f"  {j + 1}/{len(todo)}  credits ~{hl.credits_used}", flush=True)
    return list(done.values())


def timing_report(rows):
    import collections
    import statistics
    ok = [r for r in rows if r.get("lag") is not None]
    print(f"\n=== CURVE COMPLETION -> MIGRATION ({len(ok)} pools with a completing tx found of {len(rows)})")
    lags = [r["lag"] for r in ok]
    if not lags:
        return
    hist = collections.Counter(min(x, 10) for x in lags)
    print("  slots from completing buy to migration: " + ", ".join(f"{k if k < 10 else '10+'}: {v}"
                                                                  for k, v in sorted(hist.items())))
    print(f"  median {statistics.median(lags)}  mean {statistics.mean(lags):.1f}")
    same_leader = [r for r in ok if r.get("leaders") and len(set(r["leaders"])) == 1]
    print(f"  completion and migration under the same leader: {len(same_leader)}/{len(ok)}")
    print(f"  completing payer == cranker {sum(r.get('done_payer') == r.get('cranker') for r in ok)}"
          f"  == big first buyer {sum(r.get('done_payer') == r.get('buyer') for r in ok if r.get('buyer'))}")
    fails = [r.get("n_failed_before") or 0 for r in ok]
    print(f"  failed txs on the curve between completion and migration: pools with any "
          f"{sum(f > 0 for f in fails)}/{len(ok)}, median {statistics.median(fails)}, max {max(fails)}")
    fp = collections.Counter(p for r in ok for p in (r.get("failed_payers") or []) if p)
    print("  failed-attempt payers (rival crankers?): " + ", ".join(f"{k[:8]} {v}" for k, v in fp.most_common(10)))
    cr = collections.Counter(r.get("cranker") for r in ok)
    for c, n in cr.most_common(5):
        g = [r["lag"] for r in ok if r.get("cranker") == c]
        print(f"  cranker {str(c)[:8]} n {n:3d}  lag median {statistics.median(g)}  "
              f"0-slot {sum(x == 0 for x in g)}  1-slot {sum(x == 1 for x in g)}")
    dp = collections.Counter(r.get("done_payer") for r in ok)
    print("  top completing payers: " + ", ".join(f"{str(k)[:8]} {v}" for k, v in dp.most_common(8)))
    jb = [r for r in rows if r.get("mig_bundle") or r.get("big_bundle")]
    if jb:
        same = sum(1 for r in jb if r.get("mig_bundle") and r.get("mig_bundle") == r.get("big_bundle")
                   and not str(r["mig_bundle"]).startswith("err"))
        mb = sum(1 for r in jb if r.get("mig_bundle") and not str(r["mig_bundle"]).startswith("err"))
        bb = sum(1 for r in jb if r.get("big_bundle") and not str(r["big_bundle"]).startswith("err"))
        er = sum(1 for r in jb if str(r.get("mig_bundle")).startswith("err"))
        print(f"  Jito: migration in a bundle {mb}, first buy in a bundle {bb}, SAME bundle {same}, lookup errors {er}")
        for c in sorted({r.get("cls") for r in jb}, key=str):
            g = [r for r in jb if r.get("cls") == c]
            ok_b = [r for r in g if r.get("mig_bundle") and not str(r["mig_bundle"]).startswith("err")
                    and not str(r.get("big_bundle")).startswith("err")]
            print(f"    {str(c):12s} n {len(g)}  both looked up {len(ok_b)}  same bundle "
                  f"{sum(1 for r in ok_b if r.get('mig_bundle') == r.get('big_bundle'))}"
                  f"  lookup errors {sum(1 for r in g if str(r.get('mig_bundle')).startswith('err'))}")


def _owned_delta(tx, owner, mint):
    """(token change, SOL change incl. fees / tips / WSOL) of `owner` in one tx; token change over every account
    of `mint` owned by `owner`."""
    meta = tx.get("meta") or {}
    keys = he._keys(tx)
    sol = 0.0
    if owner in keys:
        i = keys.index(owner)
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        if i < len(pre) and i < len(post):
            sol += (post[i] - pre[i]) / 1e9
    tok = 0.0
    for side, sign in (("preTokenBalances", -1), ("postTokenBalances", 1)):
        for b in meta.get(side) or []:
            if b.get("owner") != owner:
                continue
            v = _amt(b)[3] or 0.0
            if b.get("mint") == mint:
                tok += sign * v
            elif b.get("mint") == WSOL:
                sol += sign * v
    return tok, sol


def hold_rows(trows, out, hl, min_buy=10.0, span_h=24.0, max_pages=3):
    """ON CHAIN per big first buyer (buy >= min_buy SOL, rows from --timing): find its token account for the mint
    in the first-buy tx (1 credit), then that account's own history oldest first (getTransactionsForAddress, 10
    credits per 100 txs, up to max_pages) to span_h after the migration: every later buy / sell / transfer of
    that token by the buyer and its SOL change (fees and tips included). Resumes from `out`."""
    import json
    done = {}
    if os.path.exists(out):
        for line in open(out):
            try:
                x = json.loads(line)
                done[x["pool"]] = x
            except ValueError:
                pass
    todo = [r for r in trows if r.get("big_sig") and r.get("buyer") and (r.get("buy_sol") or 0) >= min_buy
            and r["pool"] not in done]
    print(f"{len(todo)} big buyers to read, {len(done)} saved in {out}", flush=True)
    for j, r in enumerate(todo):
        rec = {"pool": r["pool"], "cls": r.get("cls"), "buyer": r["buyer"], "buy_sol": r.get("buy_sol")}
        t = hl._rpc("getTransaction", [r["big_sig"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}],
                    1)
        keys = he._keys(t) if t else []
        acct = mint = None
        for b in ((t or {}).get("meta") or {}).get("postTokenBalances") or []:
            if b.get("owner") == r["buyer"] and b.get("mint") != WSOL and (_amt(b)[3] or 0) > 0:
                acct, mint = keys[b["accountIndex"]], b.get("mint")
                break
        if not acct:
            rec["why"] = "no token account of the buyer in the first-buy tx"
        else:
            t0 = (t or {}).get("blockTime") or 0
            rec.update(acct=acct, mint=mint, t0=t0)
            txs, tok_net, sol_net, legs, last_px, complete = [], 0.0, 0.0, [], None, False
            opts = {"transactionDetails": "full", "sortOrder": "asc", "limit": 100,
                    "maxSupportedTransactionVersion": 1, "encoding": "jsonParsed",
                    "filters": {"blockTime": {"gte": int(t0) - 5, "lte": int(t0 + span_h * 3600)}}}
            for _p in range(max_pages):
                res = hl._rpc("getTransactionsForAddress", [acct, opts], 10)
                if res is None:
                    rec["why"] = "history call failed"
                    break
                page = res.get("data") or []
                txs += page
                tok = res.get("paginationToken")
                if not tok or not page:
                    complete = True
                    break
                opts["paginationToken"] = tok
            for x in txs:
                if (x.get("meta") or {}).get("err"):
                    continue
                dt, ds = _owned_delta(x, r["buyer"], mint)
                if abs(dt) < 1e-9 and abs(ds) < 1e-6:
                    continue
                kind = ("buy" if dt > 0 and ds < -1e-4 else "sell" if dt < 0 and ds > 1e-4
                        else "xfer_out" if dt < 0 else "xfer_in" if dt > 0 else "sol_only")
                if kind in ("buy", "sell") and dt:
                    last_px = abs(ds / dt)
                legs.append([(x.get("blockTime") or t0) - t0, kind, dt, ds])
                tok_net += dt
                sol_net += ds
            got = sum(l[2] for l in legs if l[1] in ("buy", "xfer_in"))
            rec.update(n_tx=len(txs), complete=complete, legs=legs[:60], n_legs=len(legs),
                       got=got, bag=max(0.0, tok_net), sol_net=sol_net,
                       sol_in=-sum(l[3] for l in legs if l[1] == "buy"),
                       sol_out=sum(l[3] for l in legs if l[1] == "sell"),
                       xfer_out=-sum(l[2] for l in legs if l[1] == "xfer_out"),
                       last_px=last_px)
        with open(out, "a") as f:
            f.write(json.dumps(rec) + "\n")
        done[r["pool"]] = rec
        if (j + 1) % 10 == 0:
            print(f"  {j + 1}/{len(todo)}  credits ~{hl.credits_used}", flush=True)
    return list(done.values())


def hold_report(rows, span_h=24.0):
    import statistics
    ok = [r for r in rows if r.get("got") and r.get("sol_in")]
    print(f"\n=== BIG FIRST BUYERS' REAL EXITS, on chain to {span_h:g} h after their buy ({len(ok)} buyers of "
          f"{len(rows)}; skipped: " + ", ".join(sorted({str(r.get('why')) for r in rows if r.get('why')})) + ")")
    print("  SOL = the buyer wallet's own SOL change in every tx touching its token account (fees, Jito tips and"
          " WSOL included); 'sold out' = bag left < 2% with no tokens moved to another wallet; the rest of a bag is"
          " marked at its last trade price (no impact, upper bound). A bot that batches other trades into the same"
          " tx blurs its SOL figure.")
    for c in sorted({r.get("cls") for r in ok}, key=str):
        g = [r for r in ok if r.get("cls") == c]
        so = [r for r in g if r["bag"] < 0.02 * r["got"] and r["xfer_out"] < 0.02 * r["got"]]
        xo = [r for r in g if r["xfer_out"] >= 0.02 * r["got"]]
        rest = [r for r in g if r not in so and r not in xo]
        print(f"  {str(c):12s} n {len(g):3d}  buy SOL median {statistics.median([r['sol_in'] for r in g]):7.2f}")
        if so:
            pc = [r["sol_net"] / r["sol_in"] for r in so]
            tt = [max(l[0] for l in r["legs"] if l[1] == "sell") / 60 for r in so if any(l[1] == "sell" for l in r["legs"])]
            print(f"      sold out          n {len(so):3d}  P&L % of buy mean {100 * statistics.mean(pc):+7.1f}%"
                  f" median {100 * statistics.median(pc):+7.1f}%  win {100 * sum(p > 0 for p in pc) / len(pc):3.0f}%"
                  f"  SOL mean {statistics.mean([r['sol_net'] for r in so]):+8.2f}"
                  f"  minutes to last sell median {statistics.median(tt) if tt else '-'}")
        if rest:
            pc = [(r["sol_net"] + r["bag"] * (r["last_px"] or 0)) / r["sol_in"] for r in rest]
            print(f"      still holding     n {len(rest):3d}  P&L % incl. bag at last trade price mean "
                  f"{100 * statistics.mean(pc):+7.1f}% median {100 * statistics.median(pc):+7.1f}%"
                  f"  bag left median {100 * statistics.median([r['bag'] / r['got'] for r in rest]):5.1f}%"
                  f"  history cut (> pages) {sum(not r.get('complete') for r in rest)}")
        if xo:
            print(f"      moved tokens out  n {len(xo):3d}  (to another wallet: P&L not readable here)")
        allp = [(r["sol_net"] + r["bag"] * (r["last_px"] or 0)) / r["sol_in"] for r in g if r not in xo]
        if allp:
            print(f"      all but moved-out  P&L % mean {100 * statistics.mean(allp):+7.1f}% median "
                  f"{100 * statistics.median(allp):+7.1f}%  win {100 * sum(p > 0 for p in allp) / len(allp):3.0f}%")
    byw = {}
    for r in ok:
        byw.setdefault(r["buyer"], []).append(r["sol_net"] + r["bag"] * (r["last_px"] or 0))
    print("  top buyer wallets (pools, P&L SOL incl. marked bag): " + ", ".join(
        f"{w[:8]} {len(v)} {sum(v):+.1f}" for w, v in sorted(byw.items(), key=lambda x: -len(x[1]))[:10]))


def _pool_res(tx, pool):
    """(quote SOL, tokens) held by token accounts owned by `pool` after `tx`."""
    X = Y = 0.0
    for b in ((tx or {}).get("meta") or {}).get("postTokenBalances") or []:
        if b.get("owner") != pool:
            continue
        v = _amt(b)[3] or 0.0
        if b.get("mint") == WSOL:
            X += v
        else:
            Y += v
    return X, Y


BASE_MIN = (5, 20, 60)
BASE_SOL = (5.0, 20.0, 50.0)


def baseline_rows(trows, out, hl):
    """ON CHAIN per --timing row: pool reserves after the migration tx (E0 = we crank and buy first), after the
    first buy (E1 = the big buyer got in first and we buy behind it) and at +5 / +20 / +60 min after the migration
    (last tx at or before, 10 credits each). ~32 credits per pool. Resumes from `out`."""
    import json
    done = {}
    if os.path.exists(out):
        for line in open(out):
            try:
                x = json.loads(line)
                done[x["pool"]] = x
            except ValueError:
                pass
    todo = [r for r in trows if r.get("mig_sig") and r["pool"] not in done]
    print(f"{len(todo)} pools to read, {len(done)} saved in {out}", flush=True)
    for j, r in enumerate(todo):
        pool = r["pool"]
        rec = {"pool": pool, "cls": r.get("cls"), "cranker": r.get("cranker"), "buy_sol": r.get("buy_sol")}
        gt = lambda sig: hl._rpc("getTransaction",  # noqa: E731
                                 [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}], 1)
        mt = gt(r["mig_sig"])
        bt = gt(r["big_sig"]) if r.get("big_sig") else None
        t0 = (mt or {}).get("blockTime")
        rec["e0"] = _pool_res(mt, pool) if mt else None
        rec["e1"] = _pool_res(bt, pool) if bt else None
        rec["t0"] = t0
        if t0:
            for m in BASE_MIN:
                tx = hl.last_before(pool, t0 + 60 * m)
                rec[f"x{m}"] = _pool_res(tx, pool) if tx else None
        with open(out, "a") as f:
            f.write(json.dumps(rec) + "\n")
        done[pool] = rec
        if (j + 1) % 20 == 0:
            print(f"  {j + 1}/{len(todo)}  credits ~{hl.credits_used}", flush=True)
    return list(done.values())


def fill_minutes(out, mins, hl):
    """ON CHAIN, 12-17 (Jerome: completion hold sweep up to 5 min): add pool reserves at +m min after the migration
    (last tx at or before, 10 credits per pool per minute) to every saved --baseline row that has t0 and lacks x<m>.
    Rewrites `out` atomically (.tmp + os.replace) every 20 pools, so a rerun resumes where it stopped."""
    import json
    rows = [json.loads(x) for x in open(out) if x.strip()]
    todo = [r for r in rows if r.get("t0") and any(f"x{m}" not in r for m in mins)]
    print(f"{len(todo)} of {len(rows)} saved pools need minutes {','.join(map(str, mins))} "
          f"(~{10 * len(todo) * len(mins)} credits max)", flush=True)

    def save():
        with open(out + ".tmp", "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        os.replace(out + ".tmp", out)

    for j, r in enumerate(todo):
        for m in mins:
            if f"x{m}" in r:
                continue
            tx = hl.last_before(r["pool"], r["t0"] + 60 * m)
            if tx is False:                                  # call failed: leave it for the rerun
                continue
            r[f"x{m}"] = _pool_res(tx, r["pool"]) if tx else None
        if (j + 1) % 20 == 0:
            save()
            print(f"  {j + 1}/{len(todo)}  credits ~{hl.credits_used}", flush=True)
    save()
    return rows


def _cp_trade(ent, ex, S):
    """Buy S SOL into reserves `ent`, sell the tokens into reserves `ex` (1% fee each side). Return as a fraction."""
    X0, Y0 = ent
    X1, Y1 = ex
    if X0 <= 0 or Y0 <= 0 or Y1 <= 0:
        return None
    tok = 0.99 * Y0 * S / (X0 + S)
    return 0.99 * X1 * tok / (Y1 + tok) / S - 1.0


def baseline_report(rows, fixed_sol=0.01):
    import statistics
    ok = [r for r in rows if r.get("e0") and r["e0"][0] > 1]
    print(f"\n=== FIXED BUY BEHIND EVERY MIGRATION ({len(ok)} pools of {len(rows)} read)")
    print("  E0 = our buy right after the migration (we crank and land first: ahead of the big first buy; optimistic,"
          " the later path still holds that buy); E1 = right after the first buy (the big buyer beat us; pessimistic)."
          f" Exit = whole bag sold at once into the pool's reserves at +min. Vault reserves, 1% fee per side,"
          f" {fixed_sol} SOL fixed per trade; Jito tip to win the crank NOT included.")
    groups = [("all", ok)] + [(f"cls {c}", [r for r in ok if r.get("cls") == c])
                              for c in sorted({str(r.get("cls")) for r in ok}) if c != "None"]
    for ent in ("e0", "e1"):
        for m in BASE_MIN:
            for S in BASE_SOL:
                for name, g in groups:
                    rs = []
                    for r in g:
                        if r.get(ent) and r.get(f"x{m}"):
                            v = _cp_trade(r[ent], r[f"x{m}"], S)
                            if v is not None:
                                rs.append(v - fixed_sol / S)
                    if len(rs) < 5:
                        continue
                    h = len(rs) // 2
                    print(f"  {ent} +{m:2d}m {S:4.0f} SOL  {name:18s} n {len(rs):3d}  mean {100 * statistics.mean(rs):+7.1f}%"
                          f"  median {100 * statistics.median(rs):+7.1f}%  win {100 * sum(x > 0 for x in rs) / len(rs):3.0f}%"
                          f"  SOL/trade mean {S * statistics.mean(rs):+7.2f}"
                          f"  ex-top3 mean {100 * statistics.mean(sorted(rs)[:-3]) if len(rs) > 5 else 0:+7.1f}%"
                          f"  dead(<5% SOL) {sum(r[f'x{m}'][0] < 0.05 * r[ent][0] for r in g if r.get(ent) and r.get(f'x{m}'))}")
            print()


def rebuy_report(flows, trows, brows, S=5.0, m=5):
    """FREE: what happens to a buyer that LOSES the crank race (Jerome 12-16: we crank + buy ourselves, so the
    usual big first buyer, bundled with its own migration, may revert). (A) rival crankers = payers of failed
    migrate attempts on the curve before the winning migration: did they still buy in the pool inside the flows
    window, how much, how fast. (B) the E0 +m min S SOL trade split by whether the big first buy rode in the
    migration's own Jito bundle (it would revert if we won) or arrived on its own (it would still come)."""
    import statistics
    import gradsnipe as gs
    tr = {r["pool"]: r for r in trows if r.get("mig_sig")}
    print(f"\n=== LOSING THE CRANK: DO THEY STILL BUY? ({len(tr)} timing rows)")
    print("  (A) rival crankers (payers of failed migrate attempts before the migration) buying in the pool"
          " after it, inside the flows window (~first 180 s)")
    n_pools = n_rivals = n_bought = 0
    sols, slots, big_any = [], [], []
    for pool, _ts, rows, _sc in gs.load(flows):
        r = tr.get(pool)
        if r is None:
            continue
        riv = {p for p in (r.get("failed_payers") or []) if p and p not in (r.get("cranker"), r.get("buyer"))}
        if not riv:
            continue
        mi = next((i for i, x in enumerate(rows) if gs._ok(x) and (x[gs._TOKD] or 0) > 1e8
                   and (x[gs._SOLD] or 0) > 10), None)
        if mi is None:
            continue
        C = rows[mi][gs._SLOT]
        n_pools += 1
        n_rivals += len(riv)
        for p in riv:
            b = [x for x in rows[mi + 1:] if gs._ok(x) and x[gs._PAYER] == p
                 and (x[gs._SOLD] or 0) > 0 and (x[gs._TOKD] or 0) < 0]
            if b:
                n_bought += 1
                sols.append(sum(x[gs._SOLD] for x in b))
                slots.append(b[0][gs._SLOT] - C)
        # any buy >= 10 SOL in the pool by someone other than the cranker / the big first buyer
        big_any.append(any(gs._ok(x) and (x[gs._SOLD] or 0) >= 10 and (x[gs._TOKD] or 0) < 0
                           and x[gs._PAYER] not in (r.get("cranker"), r.get("buyer")) for x in rows[mi + 1:]))
    print(f"  pools with a rival attempt in the flows file {n_pools}, rival wallets {n_rivals}, "
          f"bought anyway {n_bought} ({100 * n_bought / max(1, n_rivals):.0f}%)")
    if sols:
        print(f"  their buys: median {statistics.median(sols):.2f} SOL, max {max(sols):.1f}, sum {sum(sols):.1f};"
              f" first buy C+{statistics.median(slots):.0f} slots median")
    if big_any:
        print(f"  pools with another >= 10 SOL buy after the migration (not cranker / first buyer): "
              f"{sum(big_any)}/{len(big_any)}")
    print(f"\n  (B) E0 +{m} min {S:g} SOL (we land ahead of the first buy) by how the first buy arrived")
    def _err(v):
        return v is None or str(v).startswith("err")
    groups = {"same bundle as migration": [], "own bundle / no bundle": [], "lookup error": []}
    for b in brows:
        t = tr.get(b["pool"])
        if not t or not b.get("e0") or not b.get(f"x{m}") or b["e0"][0] <= 1:
            continue
        v = _cp_trade(b["e0"], b[f"x{m}"], S)
        if v is None:
            continue
        mb, bb = t.get("mig_bundle"), t.get("big_bundle")
        if _err(mb) or (bb is not None and str(bb).startswith("err")):
            k = "lookup error"
        elif bb and bb == mb:
            k = "same bundle as migration"
        else:
            k = "own bundle / no bundle"
        groups[k].append((v - 0.01 / S, t.get("buy_sol") or 0))
    for k, g in groups.items():
        if not g:
            print(f"  {k:26s} n 0")
            continue
        rs = [x for x, _ in g]
        print(f"  {k:26s} n {len(rs):3d}  mean {100 * statistics.mean(rs):+7.1f}%  median "
              f"{100 * statistics.median(rs):+7.1f}%  win {100 * sum(x > 0 for x in rs) / len(rs):3.0f}%  "
              f"first buy median {statistics.median([s for _, s in g]):.1f} SOL")
    e1 = [_cp_trade(b["e1"], b[f"x{m}"], S) for b in brows if b.get("e1") and b.get(f"x{m}")]
    e1 = [v - 0.01 / S for v in e1 if v is not None]
    if e1:
        print(f"  reference E1 (behind the first buy) all pools n {len(e1)} median {100 * statistics.median(e1):+.1f}%"
              f"  mean {100 * statistics.mean(e1):+.1f}%")
    print("  Read: if (A) rivals rarely buy after losing and (B) 'same bundle' carries the E0 gain, winning the crank"
          " removes the buy that pays us; the live run's E0 is then nearer the E1 row.")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pools", nargs="*")
    ap.add_argument("--flows", nargs="+")
    ap.add_argument("--suspect", type=int, default=3, help="with --flows: check the N biggest suspect pools")
    ap.add_argument("--ntx", type=int, default=4)
    ap.add_argument("--no-block", action="store_true", help="skip the getBlock position read (1 credit/pool)")
    ap.add_argument("--sample", type=int, default=0, help="with --flows: fair sample of N real migrations, summary")
    ap.add_argument("--out", default="grsample.jsonl", help="--sample rows (resumes)")
    ap.add_argument("--exits", action="store_true", help="FREE: big first buyers' own P&L from --flows + --out rows")
    ap.add_argument("--timing", default="", help="ON CHAIN: curve completion -> migration per --out row, saved here")
    ap.add_argument("--jito", action="store_true", help="with --timing: look up Jito bundle ids (bundles.jito.wtf)")
    ap.add_argument("--holds", default="", help="ON CHAIN: big first buyers' real sells to --span-h, saved here")
    ap.add_argument("--timing-rows", default="grtiming.jsonl", help="with --holds: rows written by --timing")
    ap.add_argument("--span-h", type=float, default=24.0)
    ap.add_argument("--base-min", default="", help="with --baseline FILE: only add reserves at these extra minutes"
                    " (e.g. 1,2,3,4) to the saved rows, 10 credits per pool per minute, resumes")
    ap.add_argument("--baseline", default="", help="ON CHAIN: fixed buy behind every migration, rows saved here")
    ap.add_argument("--rebuy", default="", help="FREE: --baseline rows file; with --flows + --timing-rows: do"
                    " crank losers still buy, E0 by bundle status")
    a = ap.parse_args(argv)
    pools = list(a.pools)
    if a.rebuy:
        import json
        if not a.flows:
            raise SystemExit("--rebuy needs --flows")
        trows = [json.loads(x) for x in open(a.timing_rows) if x.strip()]
        brows = [json.loads(x) for x in open(a.rebuy) if x.strip()]
        rebuy_report(a.flows, trows, brows)
        return 0
    if a.baseline:
        import json
        key = os.environ.get("HELIUS_API_KEY", "")
        if not key:
            raise SystemExit("HELIUS_API_KEY is not set (main key only)")
        hl = he.Helius(api_key=key)
        if a.base_min:
            fill_minutes(a.baseline, [int(x) for x in a.base_min.split(",") if x], hl)
            print(f"\ncredits used this run ~{hl.credits_used}")
            return 0
        trows = [json.loads(x) for x in open(a.timing_rows) if x.strip()]
        baseline_report(baseline_rows(trows, a.baseline, hl))
        print(f"\ncredits used this run ~{hl.credits_used}")
        return 0
    if a.holds:
        import json
        key = os.environ.get("HELIUS_API_KEY", "")
        if not key:
            raise SystemExit("HELIUS_API_KEY is not set (main key only)")
        hl = he.Helius(api_key=key)
        trows = [json.loads(x) for x in open(a.timing_rows) if x.strip()]
        hold_report(hold_rows(trows, a.holds, hl, span_h=a.span_h), a.span_h)
        print(f"\ncredits used this run ~{hl.credits_used}")
        return 0
    if a.exits or a.timing:
        import json
        recs = [json.loads(x) for x in open(a.out) if x.strip()]
        if a.exits:
            if not a.flows:
                raise SystemExit("--exits needs --flows")
            exits_report(a.flows, recs)
        if a.timing:
            key = os.environ.get("HELIUS_API_KEY", "")
            if not key:
                raise SystemExit("HELIUS_API_KEY is not set (main key only)")
            hl = he.Helius(api_key=key)
            timing_report(timing_rows(recs, a.timing, hl, jito=a.jito))
            print(f"\ncredits used this run ~{hl.credits_used}")
        return 0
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
