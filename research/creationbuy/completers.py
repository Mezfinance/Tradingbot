"""Who completes the curve, and does the migration + big buy still follow? (12-17, Jerome: 'why would we do the
migration ... shouldn't we push the curve to completion and let the migration bots migrate with a buy?')

FREE, no RPC: reads bundlefix rows (grbundles.jsonl = grtiming rows + retried Jito bundle ids).

Per pool: big-buy class (same bundle as migration / own bundle or none / no first buy) x where the completing buy
sat (in the migration tx / same bundle as the migration / another bundle / no bundle). For each cell: n, lag
(slots completion -> migration), completing payer == cranker / big buyer / OTHER wallet, big buy SOL median.

Then the OTHER-wallet completers: are they one-off wallets (likely ordinary buyers the bots back-ran) or a few
repeat wallets (likely the bots' own)? Repeat counts, and whether a completing wallet ever cranks or big-buys in
another pool (same operator family).

    python3 completers.py grc/grbundles.jsonl
"""
import collections
import json
import statistics
import sys


def load(path):
    out = []
    for line in open(path):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("pool") and r.get("mig_sig"):
            out.append(r)
    return out


def _err(v):
    return isinstance(v, str) and v.startswith("err")


def big_class(r):
    mb, bb = r.get("mig_bundle"), r.get("big_bundle")
    if not r.get("big_sig"):
        return "no first buy"
    if _err(mb) or _err(bb):
        return "lookup error"
    if mb and mb == bb:
        return "big buy SAME bundle as migration"
    return "big buy own bundle / none"


def done_class(r):
    mb, db = r.get("mig_bundle"), r.get("done_bundle")
    if not r.get("done_sig"):
        return "completing tx unknown"
    if r.get("done_sig") == r.get("mig_sig"):
        return "completion IN the migration tx"
    if _err(db):
        return "completion lookup error"
    if db and db == mb:
        return "completion SAME bundle as migration"
    if db:
        return "completion in ANOTHER bundle"
    return "completion not in a bundle"


def who(r):
    p = r.get("done_payer")
    if not p:
        return "unknown"
    if p == r.get("cranker"):
        return "cranker"
    if p == r.get("buyer"):
        return "big buyer"
    if p in (r.get("mig_signers") or []):
        return "migration co-signer"
    return "other"


def med(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def main(path):
    rows = load(path)
    print(f"{len(rows)} pools with a migration in {path}")
    cells = collections.defaultdict(list)
    for r in rows:
        cells[(big_class(r), done_class(r))].append(r)
    print("\n=== big-buy class x where the completing buy sat")
    for (bc, dc), rs in sorted(cells.items(), key=lambda x: (x[0][0], -len(x[1]))):
        w = collections.Counter(who(r) for r in rs)
        lags = [r.get("lag") for r in rs if r.get("lag") is not None]
        lag_s = (f"lag med {med(lags)} (0: {sum(x == 0 for x in lags)}, 1-2: {sum(1 <= x <= 2 for x in lags)}, "
                 f"3+: {sum(x >= 3 for x in lags)})") if lags else "lag ?"
        bs = med([r.get("buy_sol") for r in rs])
        print(f"  {bc:34s} | {dc:36s} n {len(rs):3d}  {lag_s}  completer: "
              + ", ".join(f"{k} {v}" for k, v in w.most_common())
              + (f"  big buy med {bs:.1f} SOL" if bs is not None else ""))

    others = [r for r in rows if who(r) == "other"]
    cnt = collections.Counter(r["done_payer"] for r in others)
    roles = collections.defaultdict(set)
    for r in rows:
        if r.get("cranker"):
            roles[r["cranker"]].add("cranks")
        if r.get("buyer"):
            roles[r["buyer"]].add("big-buys")
        for s in r.get("mig_signers") or []:
            roles[s].add("co-signs")
    print(f"\n=== OTHER-wallet completers: {len(others)} pools, {len(cnt)} distinct wallets")
    print(f"  wallets completing 1 pool {sum(v == 1 for v in cnt.values())}, 2-4 {sum(2 <= v <= 4 for v in cnt.values())}, "
          f"5+ {sum(v >= 5 for v in cnt.values())} (pools by 5+ wallets {sum(v for v in cnt.values() if v >= 5)})")
    fam = [p for p in cnt if roles.get(p)]
    print(f"  completing wallets that crank / big-buy / co-sign a migration elsewhere: {len(fam)} "
          f"({sum(cnt[p] for p in fam)} pools)")
    for p, v in cnt.most_common(12):
        cls = collections.Counter(big_class(r)[:22] for r in others if r["done_payer"] == p)
        print(f"    {p[:10]}  {v:3d} pools  roles elsewhere: {','.join(sorted(roles.get(p, ()))) or '-'}  "
              + ", ".join(f"{k} {n}" for k, n in cls.most_common()))
    sb = [r for r in others if big_class(r) == "big buy SAME bundle as migration"]
    print(f"\n  in 'big buy SAME bundle' pools: {len(sb)} completed by an OTHER wallet, "
          f"{len(set(r['done_payer'] for r in sb))} distinct wallets, "
          f"one-off wallets {sum(1 for r in sb if cnt[r['done_payer']] == 1)}")
    print("\nReading: many one-off OTHER completers inside the [completion, migrate, big buy] bundle = bots bundle"
          " someone else's\ncompleting buy and buy right behind it -> completing ourselves with a plain (non-bundle) tx"
          " could get the big buy behind us.\nA few repeat wallets = the bots' own completers -> our completion"
          " would knock them out instead.")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "grc/grbundles.jsonl")
