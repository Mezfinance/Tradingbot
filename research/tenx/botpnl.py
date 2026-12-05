"""Are the cross-pool bots profitable, how do they trade, and do they sell INTO retail buys or AFTER them?
(12-05, Jerome: $6k/day hunt, after counterparty2.out showed independent bots take 65% of the sells near retail buys.)
Read only, stdlib, no API.

Per-tx flows files only (flows-cache.jsonl): rows [t, slot, payer, d_tok, d_sol, tok_after, sol_after], d_sol > 0 = a
buy. Same classes as counterparty.py (operator / cross-pool bot / one-off / other).

1. In-slot order check. A row's tok_after must equal the previous row's tok_after + its own d_tok. The share of
   multi-tx slots whose file order chains this way says whether "before / after the retail buy" can be trusted.
2. Timing of non-retail sells around each one-off buy at slot S: S-2, S-1, same slot BEFORE it (sandwich side),
   same slot AFTER it, S+1, S+2. Selling after a buy has landed (same slot after, or S+1/S+2) is reacting to it;
   selling before it in the same slot needs the order flow in advance (front-run, closed for us).
3. Per-wallet P&L, FIFO round trips per pool (token-matched): realised SOL, hold in slots, size as % of pool SOL.
   Inventory left at the window end is marked at the last pool price (shown separately: it is unrealised and the
   pool may still be pulled). P&L is pool-side SOL (vault deltas) minus --fee-pct per side for protocol / creator fees
   that leave the vault, and no priority / Jito tips, so it is an upper bound for a copier.
4. Fast wallets (median hold <= --fast-hold slots): count, P&L, win %. Then every bot round trip held <= --fast-hold
   slots, split by the conditions at its ENTRY (price move
   into the entry slot, a one-off buy in the entry slot or the slot before) and EXIT (a one-off buy in the exit slot
   or the slot before = selling to retail), with the round-trip mean / median per bucket. A bucket that pays at our
   N+1 / hold <= 3 limits is a copy candidate; buckets that need same-slot entry are not.

    python research/tenx/botpnl.py flows-cache.jsonl --fast-hold 3 > botpnl.out
"""
import argparse
import json
from collections import Counter, defaultdict, deque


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


def is_swap(t):
    return (t[2] and t[3] is not None and t[4] is not None and t[3] != 0 and (t[3] < 0) == (t[4] > 0)
            and len(t) > 6 and t[5] and t[6])


def med(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else 0.0


def stat(xs):
    if not xs:
        return "n 0"
    return f"n {len(xs):5d}  mean {100*sum(xs)/len(xs):+6.2f}%  median {100*med(xs):+6.2f}%  win {100*sum(x > 0 for x in xs)/len(xs):3.0f}%"


def move_bucket(r):
    if r is None:
        return "no prior slot"
    for lo, lab in ((-0.2, "<= -20%"), (-0.05, "-20..-5%"), (0, "-5..0%"), (0.05, "0..+5%"), (0.2, "+5..+20%")):
        if r <= lo:
            return lab
    return "> +20%"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("flows", nargs="+")
    ap.add_argument("--op-share", type=float, default=0.25)
    ap.add_argument("--bot-pools", type=int, default=5)
    ap.add_argument("--fast-hold", type=int, default=3)
    ap.add_argument("--fee-pct", type=float, default=0.1, help="extra fee per side leaving the vault, %%")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--pulled", help="json {pool: pulled_ts or 0} for every scored pool (step 19a): bags in pulled pools are valued at 0")
    a = ap.parse_args()
    fee = a.fee_pct / 100
    pools = load(a.flows)
    pools_of = defaultdict(set)
    for pool, txs in pools.items():
        for t in txs:
            if t[2]:
                pools_of[t[2]].add(pool)

    chain_ok = chain_n = 0
    timing = defaultdict(Counter)          # offset label -> class -> sell SOL
    w_real, w_mark, w_vol = Counter(), Counter(), Counter()
    w_holds, w_pools = defaultdict(list), defaultdict(set)
    pulled = json.load(open(a.pulled)) if a.pulled else None
    bag = Counter()                        # (status) -> [cost basis, marked value] of unsold inventory at window end
    bag_cost = Counter()
    trips = []                             # (wallet, ret, hold, size_frac, entry_move, retail_at_entry, retail_at_exit)

    for pool, txs in pools.items():
        sw = [t for t in txs if is_swap(t)]
        if not sw:
            continue
        vol, ntx = Counter(), Counter()
        for t in sw:
            vol[t[2]] += abs(t[4])
            ntx[t[2]] += 1
        tot = sum(vol.values())
        top = vol.most_common(1)[0][0]

        def cls(p):
            if p == top or vol[p] >= a.op_share * tot:
                return "operator"
            if len(pools_of[p]) >= a.bot_pools:
                return "cross-pool bot"
            if ntx[p] <= 2 and len(pools_of[p]) <= 2:
                return "one-off"
            return "other"

        by_slot = defaultdict(list)
        for i, t in enumerate(sw):
            by_slot[t[1]].append(t)
        slots = sorted(by_slot)
        # 1. in-slot order check
        for s in slots:
            legs = by_slot[s]
            if len(legs) > 1:
                chain_n += 1
                if all(abs(legs[k-1][5] + legs[k][3] - legs[k][5]) <= 1e-6 * max(1.0, abs(legs[k][5]))
                       for k in range(1, len(legs))):
                    chain_ok += 1
        price = {s: by_slot[s][-1][6] / by_slot[s][-1][5] for s in slots}
        sol_end = {s: by_slot[s][-1][6] for s in slots}
        prev_slot = {s: (slots[i-1] if i else None) for i, s in enumerate(slots)}
        retail_buy_slots = {s for s in slots for t in by_slot[s] if t[4] > 0 and cls(t[2]) == "one-off"}

        # 2. timing of non-retail sells around retail buys
        for s in slots:
            legs = by_slot[s]
            idx = [k for k, t in enumerate(legs) if t[4] > 0 and cls(t[2]) == "one-off"]
            if not idx:
                continue
            k0 = idx[0]
            for k, t in enumerate(legs):
                if t[4] < 0 and cls(t[2]) != "one-off" and k != k0:
                    timing["same slot, before" if k < k0 else "same slot, after"][cls(t[2])] += -t[4]
            for ds, lab in ((-2, "S-2"), (-1, "S-1"), (1, "S+1"), (2, "S+2")):
                for t in by_slot.get(s + ds, []):
                    if t[4] < 0 and cls(t[2]) != "one-off":
                        timing[lab][cls(t[2])] += -t[4]

        # 3. per-wallet FIFO round trips
        lots = defaultdict(deque)          # wallet -> deque[[tok, sol_cost, slot]]
        last_p = price[slots[-1]]
        for s in slots:
            for t in by_slot[s]:
                p = t[2]
                c = cls(p)
                if c != "cross-pool bot":      # P&L only where the wallet is a bot, not this pool's operator
                    continue
                w_pools[p].add(pool)
                w_vol[p] += abs(t[4])
                if t[4] > 0:               # buy: tokens out of pool
                    lots[p].append([-t[3], t[4] * (1 + fee), s])
                    continue
                tok, got = t[3], -t[4] * (1 - fee)
                while tok > 1e-9 and lots[p]:
                    lot = lots[p][0]
                    take = min(tok, lot[0])
                    cost = lot[1] * take / lot[0]
                    proceeds = got * take / t[3]
                    hold = s - lot[2]
                    w_real[p] += proceeds - cost
                    w_holds[p].append(hold)
                    ps = prev_slot[lot[2]]
                    entry_move = None
                    if ps is not None and prev_slot.get(ps) is not None:
                        entry_move = price[ps] / price[prev_slot[ps]] - 1
                    ret = proceeds / cost - 1 if cost > 0 else 0.0
                    trips.append((p, ret, hold, cost / max(sol_end.get(lot[2], 1), 1e-9), entry_move,
                                  lot[2] in retail_buy_slots or (prev_slot[lot[2]] in retail_buy_slots),
                                  s in retail_buy_slots or prev_slot[s] in retail_buy_slots))
                    lot[0] -= take
                    lot[1] -= cost
                    tok -= take
                    if lot[0] <= 1e-9:
                        lots[p].popleft()
        status = ("no scorer record" if pulled is None or pool not in pulled else
                  "pulled (scorer)" if pulled[pool] else "not pulled (scorer)")
        for p, dq in lots.items():
            for tok, cost, _ in dq:
                w_mark[p] += tok * last_p * (1 - fee) - cost
                bag[status] += tok * last_p * (1 - fee)
                bag_cost[status] += cost

    print(f"pools {len(pools)}; in-slot order chains on reserves in {100*chain_ok/max(chain_n,1):.0f}% of "
          f"{chain_n} multi-tx slots (below ~90%: treat 'same slot before/after' as unreliable)")
    print("\nnon-retail sell SOL around a one-off buy at slot S (share of all such sell SOL, by class)")
    allv = sum(sum(c.values()) for c in timing.values())
    for lab in ("S-2", "S-1", "same slot, before", "same slot, after", "S+1", "S+2"):
        c = timing[lab]
        v = sum(c.values())
        print(f"  {lab:18} {100*v/max(allv,1):5.1f}%   " +
              ", ".join(f"{k} {100*x/max(v,1):.0f}%" for k, x in c.most_common()))

    real_all = sum(w_real.values())
    print("\nunsold bot inventory at the end of the captured window (~180 s), marked at the last swap price."
          "\nAn LP withdrawal takes SOL and tokens out in proportion, so the price does NOT drop on a pull: a mark"
          "\nat the last price counts a rugged bag at full value although nothing is left to sell into.")
    for st in sorted(bag_cost):
        print("  %-22s cost %9.1f SOL  marked %9.1f SOL  -> marked P&L %+9.1f, at zero %+9.1f" % (
            st, bag_cost[st], bag[st], bag[st] - bag_cost[st], -bag_cost[st]))
    if pulled is not None:
        np_ = bag["not pulled (scorer)"] - bag_cost["not pulled (scorer)"]
        print("  class total: realised %+.1f SOL; + not-pulled bags marked %+.1f; pulled bags at zero %+.1f; "
              "no-record bags at zero %+.1f / marked %+.1f" % (
                  real_all, np_, -bag_cost["pulled (scorer)"], -bag_cost["no scorer record"],
                  bag["no scorer record"] - bag_cost["no scorer record"]))
        print("  -> bots' P&L with every pulled bag at 0: %+.1f SOL (no-record bags marked) / %+.1f SOL "
              "(no-record bags at 0, the floor)" % (
                  real_all + np_ - bag_cost["pulled (scorer)"] + bag["no scorer record"] - bag_cost["no scorer record"],
                  real_all + np_ - bag_cost["pulled (scorer)"] - bag_cost["no scorer record"]))
    wallets = list(w_holds)
    fast = [p for p in wallets if med(w_holds[p]) <= a.fast_hold]
    slow = [p for p in wallets if p not in set(fast)]
    print(f"\ncross-pool bots with >= 1 closed round trip: {len(wallets)} (fast = median hold <= {a.fast_hold} slots)")
    for lab, grp in (("fast", fast), ("slow", slow)):
        r = sum(w_real[p] for p in grp)
        m = sum(w_mark[p] for p in grp)
        win = sum(w_real[p] > 0 for p in grp)
        print(f"  {lab:5} {len(grp):6d} wallets  realised {r:+10.1f} SOL  marked inventory {m:+10.1f} SOL  "
              f"realised>0 {100*win/max(len(grp),1):3.0f}%  per wallet-pool {r/max(sum(len(w_pools[p]) for p in grp),1):+.3f} SOL")
    print(f"\ntop {a.top} cross-pool bots by realised SOL")
    print("  wallet    realised   marked  pools  trips  med hold  hold<=3  med size % pool SOL")
    size_of = defaultdict(list)
    for p, ret, hold, sz, *_ in trips:
        size_of[p].append(sz)
    for p in sorted(wallets, key=lambda q: -w_real[q])[:a.top]:
        h = w_holds[p]
        print(f"  {p[:8]}  {w_real[p]:+8.2f}  {w_mark[p]:+7.2f}  {len(w_pools[p]):5d}  {len(h):5d}  {med(h):8.0f}  "
              f"{100*sum(x <= 3 for x in h)/len(h):6.0f}%  {100*med(size_of[p]):8.2f}")

    fs = set(fast)
    ft = [x for x in trips if x[2] <= a.fast_hold]
    print(f"\nALL bots' round trips held <= {a.fast_hold} slots: {stat([x[1] for x in ft])}")
    print(f"  of which fast wallets: {stat([x[1] for x in ft if x[0] in fs])}")
    print(f"  all bots' round trips held > {a.fast_hold}: {stat([x[1] for x in trips if x[2] > a.fast_hold])}")
    print("  by hold (0 = in and out in the same slot, not copyable at N+1):")
    for h in range(a.fast_hold + 1):
        print(f"    hold {h}: {stat([x[1] for x in ft if x[2] == h])}")
    ft1 = [x for x in ft if x[2] >= 1]
    print("  hold >= 1, by price move into the entry slot (previous traded slot vs the one before):")
    for lab in ("<= -20%", "-20..-5%", "-5..0%", "0..+5%", "+5..+20%", "> +20%", "no prior slot"):
        print(f"    {lab:14} {stat([x[1] for x in ft1 if move_bucket(x[4]) == lab])}")
    print("  hold >= 1, retail (one-off) buy in the entry slot or the slot before:")
    for v in (True, False):
        print(f"    {str(v):5}  {stat([x[1] for x in ft1 if x[5] == v])}")
    print("  hold >= 1, retail buy in the exit slot or the slot before (selling to retail):")
    for v in (True, False):
        print(f"    {str(v):5}  {stat([x[1] for x in ft1 if x[6] == v])}")


if __name__ == "__main__":
    main()
