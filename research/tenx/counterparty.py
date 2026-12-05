"""Who trades in hand-made pumpswap pools? (12-05, Jerome: $6k/day, keep digging.) Read only, stdlib, no API.

Per-tx flows files only (flows-cache.jsonl from watch.db, or any helius.launch_record-shaped file): rows
[t, slot, payer, d_tok, d_sol, tok_after, sol_after], d_sol > 0 = SOL into the pool (a buy). Each fee payer is put in
one class per pool:
  * operator: the pool's top payer by SOL volume, plus any payer funding >= --op-share of the pool's volume
  * cross-pool bot: trades in >= --bot-pools pools in the file (not the pool's operator)
  * one-off: <= 2 txs in the pool and seen in <= 2 pools (retail-like)
  * other
For each class: share of txs and of SOL volume, and its NET SOL into pools (buys - sells; positive = SOL the class
left behind in the window; LP pulls excluded). The one-off class's net SOL is the outside money that everyone else
(operators, bots, us) competes for; scaled to pools/day it is the pie a hold <= 3 strategy is fishing in. Files only
cover the first minutes of each pool, so the pie is a lower bound on the whole life.

    python counterparty.py flows-cache.jsonl [more.jsonl] --pools-per-day 958 --sol-usd 55 > counterparty.out
"""
import argparse
import json
from collections import Counter, defaultdict


def load(paths):
    out = {}
    for p in paths:
        with open(p) as fh:
            first = fh.read(1)
            fh.seek(0)
            rows = json.load(fh) if first == "[" else (json.loads(l) for l in fh if l.strip())
            for r in rows:
                rec = r.get("rec") or r
                txs = rec.get("txs")
                pool = r.get("pool")
                if pool and txs and pool not in out and not str(r.get("token_mint") or "").endswith("pump"):
                    if any(len(t) > 4 and t[2] for t in txs):
                        out[pool] = txs
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("flows", nargs="+")
    ap.add_argument("--op-share", type=float, default=0.25)
    ap.add_argument("--bot-pools", type=int, default=5)
    ap.add_argument("--pools-per-day", type=float, default=958)
    ap.add_argument("--sol-usd", type=float, default=55)
    a = ap.parse_args()
    pools = load(a.flows)
    pools_of = defaultdict(set)
    for pool, txs in pools.items():
        for t in txs:
            if t[2]:
                pools_of[t[2]].add(pool)
    cls_tx, cls_vol, cls_net = Counter(), Counter(), Counter()
    span = []
    sell_to_retail = Counter()        # class -> SOL sold within +-2 slots of a one-off buy (SOL-weighted share)
    bot_ops = defaultdict(set)        # cross-pool bot -> operators (pool top payers) it shared a pool with
    bot_vol = Counter()
    for pool, txs in pools.items():
        vol, ntx = Counter(), Counter()
        for t in txs:
            if not t[2] or t[4] is None or t[3] is None:
                continue
            if (t[3] < 0) == (t[4] > 0) and t[3] != 0:          # swap: token and SOL move opposite
                vol[t[2]] += abs(t[4])
                ntx[t[2]] += 1
        tot = sum(vol.values())
        if not tot:
            continue
        top = vol.most_common(1)[0][0]
        span.append(max(t[0] for t in txs) - min(t[0] for t in txs))
        cls_of = {}
        by_slot = defaultdict(list)
        for t in txs:
            p = t[2]
            if p not in vol:
                continue
            if not ((t[3] < 0) == (t[4] > 0) and t[3] != 0):
                continue
            if p == top or vol[p] >= a.op_share * tot:
                c = "operator"
            elif len(pools_of[p]) >= a.bot_pools:
                c = "cross-pool bot"
            elif ntx[p] <= 2 and len(pools_of[p]) <= 2:
                c = "one-off"
            else:
                c = "other"
            cls_tx[c] += 1
            cls_vol[c] += abs(t[4])
            cls_net[c] += t[4]
            cls_of[p] = c
            by_slot[t[1]].append((c, t[4]))
            if c == "cross-pool bot":
                bot_ops[p].add(top)
                bot_vol[p] += abs(t[4])
        for slot, legs in by_slot.items():
            if not any(c == "one-off" and d > 0 for c, d in legs):
                continue
            for ds in (-2, -1, 0, 1, 2):
                for c, d in by_slot.get(slot + ds, []):
                    if d < 0 and c != "one-off":
                        sell_to_retail[c] += -d
    n = len(span)
    print(f"pools with per-tx payers: {n}; median window {sorted(span)[n//2] if n else 0:.0f} s")
    T, V = sum(cls_tx.values()), sum(cls_vol.values())
    print("class            tx%    SOL vol%   net SOL into pools per pool (+ = left behind)")
    for c in ("operator", "cross-pool bot", "other", "one-off"):
        print(f"{c:15} {100*cls_tx[c]/max(T,1):5.1f}   {100*cls_vol[c]/max(V,1):7.1f}   {cls_net[c]/max(n,1):+9.3f}")
    st = sum(sell_to_retail.values())
    if st:
        print("\nwho sells within 2 slots of a one-off buy (share of that sell SOL): " +
              ", ".join(f"{c} {100*v/st:.0f}%" for c, v in sell_to_retail.most_common()))
    if bot_ops:
        bv = sum(bot_vol.values())
        fleet = sum(v for b, v in bot_vol.items() if len(bot_ops[b]) <= 2)
        nb = sorted(len(pools_of[b]) for b in bot_ops)
        print(f"cross-pool bots: {len(bot_ops)} wallets, median pools each {nb[len(nb)//2]}, max {nb[-1]}; "
              f"volume share of bots that only ever share pools with <= 2 operators (likely one operator's fleet): "
              f"{100*fleet/max(bv,1):.0f}%")
        top_bots = bot_vol.most_common(5)
        for b, v in top_bots:
            print(f"  {b[:8]}  {v:,.0f} SOL vol, {len(pools_of[b])} pools, {len(bot_ops[b])} distinct operators")
    pie = cls_net["one-off"] / max(n, 1)
    print(f"\none-off (retail-like) net SOL per pool in the window: {pie:+.3f} SOL; x {a.pools_per_day:g} pools/day = "
          f"{pie*a.pools_per_day:+,.0f} SOL/day (${pie*a.pools_per_day*a.sol_usd:+,.0f}/day) across ALL takers, "
          f"vs $6,000/day = {6000/a.sol_usd:,.0f} SOL/day")


if __name__ == "__main__":
    main()
