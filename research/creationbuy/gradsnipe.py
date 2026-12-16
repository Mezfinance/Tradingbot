"""Graduation snipe, real migrations only (12-16, Jerome after graddiag: 'we can get there quick, we're doing N+0.5 a
lot at the moment'; coordinator: explain the giant slot-0 legs and rerun on real migrations only).

What graddiag showed about the first run (creation_buy.py on flows-grad.jsonl):
  * flows-grad.jsonl is every Pumpswap pool of a mint ending 'pump', not only migrations: payer 9C4nRv.. made 111
    pools with median seed 0.47 SOL, Gygj9Q.. 28 at 0.37. A pump.fun MigrateV2 pool opens with ~67-80 SOL and
    ~2.07e8 tokens (the curve's leftover).
  * the top 'winners' all had a second row in slot C taking ~98% of the tokens for thousands of SOL (842-18,156).
    Those reserves follow constant product, but nobody pays 18k SOL into a fresh graduation, so either the quote
    vault read is wrong for those pools or it is not a market buy. Either way it is in the same slot as the
    creation, so no snipe gets in front of it: N best's +45% mean was that leg, capped at +300% per trade.
  * every 'rug' was the 50% SOL floor; no LP-pull row. Migration LP is burned (BROK checked), so a SOL drop is a
    dump that a seller can still exit into, at a price.

This script, stdlib + creation_buy helpers, flows-grad.jsonl on the Mac, free:
  universe  = pools whose creation row has seed SOL in [--seed-lo, --seed-hi] and tokens in [--tok-lo, --tok-hi]
              (real migrations); pools where any row in the window holds more than --max-sol-x x the seed SOL are
              'suspect' (the giant leg) and kept OUT of the main table (listed with their pool ids for gradcheck.py);
  entries   = 'N first' right behind the migration tx, 'N+0.5' behind half of the other slot-C txs (Jerome's live
              landing), 'N+1' at the end-of-C price; the hold counts slots from the landing slot (N first and N+0.5
              sell at the end of C+hold-1, N+1 at the end of C+hold), as creation_buy;
  exits     = NEW rule: -100% only on an LP-pull row (both vaults out); otherwise the exit is priced at the pool's
              real reserves at the end of the hold (a dump shows as a loss, not -100%). OLD rule (creation_buy:
              SOL <= 50% of entry = -100%) printed beside it.
  costs     = 1% round trip; sized row = 0.5% of pool SOL with constant-product impact both ways.

    python research/creationbuy/gradsnipe.py --flows flows-grad.jsonl > gradsnipe2.out
"""
from __future__ import annotations

import argparse
import collections
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
import creation_buy as cb  # noqa: E402
from tradingbot import flurry_study as fl  # noqa: E402

_SEC, _SLOT, _PAYER, _TOKD, _SOLD, _TOKA, _SOLA = range(7)
ENTRIES = ("N first", "N+0.5", "N+1")


def _ok(r):
    return r[_SLOT] is not None and not cb._failed(r)


def trade(rows, k, exit_slot, old_rule):
    """Buy right after successful row k, sell at the end of exit_slot. (gross, leg) or None; gross -1.0 on a rug."""
    entry, sol0 = cb._price(rows[k]), rows[k][_SOLA]
    if not entry or not sol0:
        return None
    floor = (1.0 - fl.PULL_DROP_FRAC) * sol0
    sol_x = sol0
    for r in rows[k + 1:]:
        if not _ok(r):
            continue
        if r[_SLOT] > exit_slot:
            break
        if fl.classify(r[_TOKD] or 0.0, r[_SOLD] or 0.0) == "pull":
            return -1.0, None
        if r[_SOLA] is not None:
            if old_rule and r[_SOLA] <= floor:
                return -1.0, None
            sol_x = r[_SOLA]
    px = cb.end_price(rows, exit_slot)
    if not px or sol_x <= 0:
        return None
    g = px / entry
    return g - 1.0, (g, sol0, sol_x)


def classify_pool(rows, a):
    """(kind, info) with kind in 'no creation tx' / 'not a migration' / 'suspect' / 'ok'."""
    ci = cb.creation_row(rows)
    if ci is None:
        return "no creation tx", None
    seed_sol, seed_tok = rows[ci][_SOLA] or 0.0, rows[ci][_TOKA] or 0.0
    info = {"ci": ci, "C": rows[ci][_SLOT], "seed_sol": seed_sol, "seed_tok": seed_tok, "payer": rows[ci][_PAYER]}
    if not (a.seed_lo <= seed_sol <= a.seed_hi and a.tok_lo <= seed_tok <= a.tok_hi):
        return "not a migration", info
    big = None
    for i, r in enumerate(rows[ci + 1:], ci + 1):
        if _ok(r) and (r[_SOLA] or 0.0) > a.max_sol_x * seed_sol:
            big = i
            break
    if big is not None:
        r = rows[big]
        info.update(big_row=big, big_slot=r[_SLOT] - info["C"], big_sol=r[_SOLA], big_sold=r[_SOLD],
                    big_tokd=r[_TOKD], big_payer=r[_PAYER])
        return "suspect", info
    return "ok", info


def pool_trades(rows, info, hold, old_rule):
    ci, C = info["ci"], info["C"]
    cidx = [i for i in range(ci + 1, len(rows)) if _ok(rows[i]) and rows[i][_SLOT] == C]
    k_half = cidx[(len(cidx) + 1) // 2 - 1] if cidx else ci     # behind half (rounded up) of the other slot-C txs
    k_end = cidx[-1] if cidx else ci
    return {"N first": trade(rows, ci, C + hold - 1, old_rule),
            "N+0.5": trade(rows, k_half, C + hold - 1, old_rule),
            "N+1": trade(rows, k_end, C + hold, old_rule)}, len(cidx)


def _q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")


def load(paths):
    seen = set()
    for path in paths:
        metas, have = fl.flows_from_file(path)
        for m in metas:
            if m["pool"] in seen:
                continue
            seen.add(m["pool"])
            rec = have.get(m["pool"])
            if isinstance(rec, dict) and "txs" in rec:
                yield m["pool"], float(m.get("create_ts") or rec.get("create_ts") or 0), rec["txs"] or []


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--holds", default="2,3,4,10,25,75,150")
    ap.add_argument("--seed-lo", type=float, default=50.0)
    ap.add_argument("--seed-hi", type=float, default=100.0)
    ap.add_argument("--tok-lo", type=float, default=1.9e8)
    ap.add_argument("--tok-hi", type=float, default=2.2e8)
    ap.add_argument("--max-sol-x", type=float, default=5.0, help="row SOL above this x seed SOL = suspect pool")
    a = ap.parse_args(argv)
    holds = [int(x) for x in a.holds.split(",") if x.strip()]

    pools, kinds, payers, suspects = [], collections.Counter(), collections.defaultdict(list), []
    for pool, ts, rows in load(a.flows):
        kind, info = classify_pool(rows, a)
        kinds[kind] += 1
        if info:
            payers[(info["payer"] or "?")[:12]].append((kind, info["seed_sol"]))
        if kind == "suspect":
            suspects.append((pool, info))
        if kind == "ok":
            pools.append((pool, ts, rows, info))

    L = [f"Graduation snipe, real migrations only: seed SOL {a.seed_lo:g}-{a.seed_hi:g}, tokens "
         f"{a.tok_lo:.3g}-{a.tok_hi:.3g}; suspect = a row over {a.max_sol_x:g}x seed SOL; cost "
         f"{100 * cb.COST:g}% round trip; NEW rug rule = LP-pull row only, else exit at real reserves",
         "pools: " + ", ".join(f"{k} {v}" for k, v in kinds.most_common()), ""]
    L.append("== creation payers (kind counts, median seed SOL)")
    for p, xs in sorted(payers.items(), key=lambda kv: -len(kv[1]))[:12]:
        c = collections.Counter(k for k, _ in xs)
        L.append(f"  {p:12s} {len(xs):4d} pools  seed med {statistics.median(s for _, s in xs):8.2f}  "
                 + ", ".join(f"{k} {v}" for k, v in c.most_common()))
    L.append("")
    if pools:
        ss = [i["seed_sol"] for _, _, _, i in pools]
        L.append(f"real migrations kept: {len(pools)}  seed SOL p10 {_q(ss, .1):.1f} median {_q(ss, .5):.1f} "
                 f"p90 {_q(ss, .9):.1f}")
    L.append(f"suspect pools (giant leg; full ids for gradcheck.py): {len(suspects)}")
    for pool, i in sorted(suspects, key=lambda x: -(x[1]["big_sol"] or 0))[:10]:
        L.append(f"  {pool}  seed {i['seed_sol']:.1f} SOL  row slot C+{i['big_slot']} payer {(i['big_payer'] or '?')[:12]}"
                 f"  SOL {i['big_sold']:+.1f} -> {i['big_sol']:.1f}  tokens {i['big_tokd']:+.4g}")
    L.append("")
    if not pools:
        print("\n".join(L + ["no real migration pools: check --seed-lo/--seed-hi/--tok-lo/--tok-hi"]))
        return 0

    nC = []
    tmed = statistics.median(ts for _, ts, _, _ in pools)
    for h in holds:
        L.append(f"######## hold {h} slots (~{h * cb.SLOT_S:.1f} s)")
        for name in ENTRIES:
            new, old = [], []
            for pool, ts, rows, info in pools:
                tn, k = pool_trades(rows, info, h, False)
                to, _ = pool_trades(rows, info, h, True)
                if h == holds[0] and name == ENTRIES[0]:
                    nC.append(k)
                if tn[name] is not None:
                    new.append((pool, ts, tn[name]))
                if to[name] is not None:
                    old.append(to[name])
            L.append(f"== {name}")
            L.append("  net 1%, new rule   " + cb.stats([cb.net(g, lg) for _, _, (g, lg) in new]))
            L.append("  0.5% of pool + 1%  " + cb.stats([cb.net(g, lg, frac=cb.FRAC) for _, _, (g, lg) in new]))
            L.append("  gross, new rule    " + cb.stats([cb.net(g, lg, cost=0.0) for _, _, (g, lg) in new]))
            L.append("  net 1%, OLD rule   " + cb.stats([cb.net(g, lg) for g, lg in old]))
            L.append(f"  flat holds: {cb._pct([g for _, _, (g, _) in new], lambda g: abs(g) < 1e-12)}")
            for lab, keep in (("time half 1", lambda p, t: t <= tmed), ("time half 2", lambda p, t: t > tmed),
                              ("hash half A", lambda p, t: cb._half(p) == 0),
                              ("hash half B", lambda p, t: cb._half(p) == 1)):
                L.append(f"  {lab:18s} " + cb.stats([cb.net(g, lg) for p, t, (g, lg) in new if keep(p, t)]))
        if h == holds[0] and nC:
            L.append(f"  (other successful txs in slot C after the migration: median {_q(nC, .5)}, p90 {_q(nC, .9)},"
                     f" pools with none {sum(1 for x in nC if x == 0)})")
        L.append("")
    print("\n".join(L), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
