"""Why does creation_buy.py look 'insane' on graduation pools? (12-16, Jerome: gradsnipe.out showed N best +45% mean
at hold 2 and 50-55% 'rugs' from hold 25 on pump.fun graduations, whose LP is burned at migration.)

Read only, stdlib + creation_buy. For flows-grad.jsonl it prints:
  1. who sends the creation tx (top payers) and the seed SOL / tokens by payer: a pump.fun migration should come from
     one migration authority with ~80 SOL; other payers = pools someone made by hand on a pump mint;
  2. for every N best trade at --hold (default 25) that counted as a rug, WHY: an LP-pull row (both vaults out), the
     SOL floor (pool SOL <= 50% of entry SOL), or the scorer pulled_ts; with the lowest SOL ratio seen;
  3. the first --rows rows of the --top best N best trades at hold 2 and of --nrug rug pools: slot after C, payer,
     token / SOL change, token / SOL after, price vs the seed price, class.

    python research/creationbuy/graddiag.py --flows flows-grad.jsonl > graddiag.out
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


def rug_cause(rows, k, exit_slot):
    entry_sol = rows[k][_SOLA]
    if entry_sol is None:
        return None, None
    lo = 1.0
    for r in rows[k + 1:]:
        if r[_SLOT] is None or cb._failed(r):
            continue
        if r[_SLOT] > exit_slot:
            break
        if fl.classify(r[_TOKD] or 0.0, r[_SOLD] or 0.0) == "pull":
            return "pull row", lo
        if r[_SOLA] is not None and entry_sol:
            lo = min(lo, r[_SOLA] / entry_sol)
            if r[_SOLA] <= (1.0 - fl.PULL_DROP_FRAC) * entry_sol:
                return "SOL floor", lo
    return "none", lo


def dump(rows, ci, n, tag):
    C = rows[ci][_SLOT]
    p0 = cb._price(rows[ci])
    print(f"  {tag}")
    print("    slot+  payer   tok_d            sol_d       tok_after        sol_after   px/seed  class  fail")
    for r in rows[ci:ci + n]:
        px = cb._price(r)
        cls = fl.classify(r[_TOKD] or 0.0, r[_SOLD] or 0.0)
        print(f"    {(r[_SLOT] - C) if r[_SLOT] is not None else '?':>5} {str(r[_PAYER])[:6]:6s} "
              f"{(r[_TOKD] or 0):>14.6g} {(r[_SOLD] or 0):>12.6g} {(r[_TOKA] or 0):>14.6g} {(r[_SOLA] or 0):>12.6g} "
              f"{(px / p0) if px and p0 else float('nan'):>8.3f}  {cls:5s}  {int(cb._failed(r))}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--hold", type=int, default=25)
    ap.add_argument("--top", type=int, default=6)
    ap.add_argument("--nrug", type=int, default=4)
    ap.add_argument("--rows", type=int, default=14)
    a = ap.parse_args(argv)
    pools = []
    for path in a.flows:
        metas, have = fl.flows_from_file(path)
        for m in metas:
            rec = have.get(m["pool"])
            rows = (rec or {}).get("txs") if isinstance(rec, dict) else None
            if not rows:
                continue
            ci = cb.creation_row(rows)
            if ci is None:
                continue
            pools.append((m["pool"], rows, ci))
    print(f"pools with a creation tx: {len(pools)}\n")

    by_payer = collections.defaultdict(list)
    for pool, rows, ci in pools:
        by_payer[rows[ci][_PAYER]].append((rows[ci][_SOLA] or 0.0, rows[ci][_TOKA] or 0.0))
    print("1. CREATION TX PAYERS (top 8): pools, seed SOL median / min / max, seed tokens median")
    for p, xs in sorted(by_payer.items(), key=lambda kv: -len(kv[1]))[:8]:
        s = [x[0] for x in xs]
        print(f"  {str(p)[:12]:12s} {len(xs):4d}  SOL {statistics.median(s):9.2f} {min(s):9.2f} {max(s):9.2f}  "
              f"tok {statistics.median([x[1] for x in xs]):.4g}")
    print(f"  other payers: {sum(len(v) for k, v in by_payer.items()) - sum(len(v) for k, v in sorted(by_payer.items(), key=lambda kv: -len(kv[1]))[:8])}\n")

    print(f"2. N best at hold {a.hold}: rug cause (entry >= {cb.MIN_SOL:g} SOL)")
    cause = collections.Counter()
    rugs, wins = [], []
    top_payer = max(by_payer, key=lambda k: len(by_payer[k])) if by_payer else None
    for pool, rows, ci in pools:
        if (rows[ci][_SOLA] or 0) < cb.MIN_SOL:
            continue
        C = rows[ci][_SLOT]
        c, lo = rug_cause(rows, ci, C + a.hold - 1)
        grp = "top payer" if rows[ci][_PAYER] == top_payer else "other payer"
        cause[(grp, c)] += 1
        if c in ("pull row", "SOL floor"):
            rugs.append((pool, rows, ci, c, lo))
        t = cb.trade(rows, ci, C + 1, None)
        if t:
            wins.append((t[0], pool, rows, ci))
    for k, v in sorted(cause.items()):
        print(f"  {k[0]:11s} {k[1]:9s} {v}")
    print()
    print(f"3. top {a.top} N best trades at hold 2 (gross)")
    for g, pool, rows, ci in sorted(wins, key=lambda x: -x[0])[:a.top]:
        dump(rows, ci, a.rows, f"{pool}  gross {100 * g:+.1f}%  creator {str(rows[ci][_PAYER])[:12]}")
    print(f"\n   first {a.nrug} rug pools at hold {a.hold}")
    for pool, rows, ci, c, lo in rugs[:a.nrug]:
        dump(rows, ci, a.rows, f"{pool}  {c}  min SOL ratio {lo:.3f}  creator {str(rows[ci][_PAYER])[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
