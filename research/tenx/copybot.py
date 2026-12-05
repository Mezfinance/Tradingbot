"""Can we copy the profitable cross-pool bots at OUR limits? (12-05, Jerome: "let's just copy the profitable strategy".)
Read only, stdlib, no API. Per-tx flows files only (flows-cache.jsonl), rows [t, slot, payer, d_tok, d_sol, tok_after,
sol_after], d_sol > 0 = buy.

botpnl.out said the bots that make money hold ~18-42 slots at ~0.3% of pool SOL. This tests two copyable versions,
always: signal seen at slot N, we land at N+1 (price at the end of N+1), sell at the end of N+1+h for h in --holds
(default 20,30,40), size --frac of pool SOL at N (0.3%, also mid and 0.5%), constant-product impact on both legs,
minus --cost-pct round trip (1%), rug guard on (pool SOL at or below 50% of its value at N anywhere in the hold =
-100%), skip pools under --min-sol SOL at N, one position per pool at a time, and a trade whose exit falls after
the pool's captured window (~180 s) is dropped and counted (censored).

A. Wallet copy. Pools are split in TIME (first tx): rank cross-pool bots (>= 5 pools in the training half) by
   realised FIFO SOL in the training half; in the test half follow every buy of the chosen bots (top --top-bots with
   >= --min-trips trips and realised > 0). Exit at fixed hold h, or 'mirror' = the slot after the bot's next sell
   in that pool (capped at the largest hold). Run both ways (train early/test late, then reversed). Control rows:
   copy every cross-pool bot buy, and the chosen bots' buys with the training half.
B. Entry conditions without wallets (what the profitable bots buy into, then the same conditions on every slot).
   Features at N: pool age (s since the pool's first tx), price move over the last 10 slots, new-wallet buys in the
   last 10 slots (a payer's first tx in this pool and seen in <= 1 earlier pool, i.e. causal 'retail'). First the
   buckets of the chosen bots' buys vs all bot buys (where do winners buy?), then each bucket traded on every slot
   (one position per pool), training half vs test half. A bucket counts only if both halves pay at 0.3%.

Fires/day = test-half fires / test-half days (from t); per pool too, x 958 hand-made pools/day (capacity.out) as a
rough market figure (the flows-cache sample is not a random sample of pools, so treat it as an order of magnitude).

    python research/tenx/copybot.py flows-cache.jsonl > copybot.out
"""
import argparse
import bisect
import hashlib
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
                    sw = [t for t in txs if is_swap(t)]
                    if sw:
                        ct = float(rec.get("create_ts") or r.get("create_ts") or 0)
                        ok = [t for t in txs if len(t) > 6 and t[1] is not None and t[6] is not None
                              and not (len(t) > 8 and t[8] is True) and not (t[5] == 0 and t[6] == 0)]
                        out[pool] = (sw, ok, ct, bool(rec.get("complete")), float(rec.get("window_s") or 180))
    return out


def is_swap(t):
    return (len(t) > 6 and t[2] and t[3] is not None and t[4] is not None and t[3] != 0 and (t[3] < 0) == (t[4] > 0)
            and t[5] and t[6])


def ts(t):
    x = float(t or 0)
    return x / 1000 if x > 1e12 else x


def med(xs):
    xs = sorted(xs)
    return xs[len(xs) // 2] if xs else 0.0


def half_of(pool):
    return "A" if hashlib.md5(pool.encode()).digest()[0] % 2 == 0 else "B"


class Pool:
    def __init__(self, pid, data):
        sw, rows, ct, complete, window = data
        self.pid = pid
        self.ct, self.complete, self.window = ct, complete, window
        # every successful row (swaps AND liquidity adds / withdrawals): an LP pull is not a swap but its
        # sol_after shows the drop, so the trap scan reads these
        self.rows = sorted((r[1], r[6]) for r in rows)
        self.pull_rel = None          # seconds after creation of the scorer's LP pull (watch_launch_live.pulled_ts)
        self.trap_kind = Counter()
        self.by = defaultdict(list)
        for t in sw:
            self.by[t[1]].append(t)
        self.slots = sorted(self.by)
        self.t0 = 0.0
        self.t_of = {s: float(self.by[s][-1][0] or 0) for s in self.slots}      # seconds after pool creation
        self.sol = {s: self.by[s][-1][6] for s in self.slots}
        self.px = {s: self.by[s][-1][6] / self.by[s][-1][5] for s in self.slots}
        self.idx = {s: i for i, s in enumerate(self.slots)}

    def at(self, s):
        """(price, sol) at the end of slot s = last traded slot <= s."""
        i = self._le(s)
        if i < 0:
            return None
        x = self.slots[i]
        return self.px[x], self.sol[x]

    def _le(self, s):
        lo, hi = 0, len(self.slots) - 1
        if s < self.slots[0]:
            return -1
        while lo < hi:
            m = (lo + hi + 1) // 2
            if self.slots[m] <= s:
                lo = m
            else:
                hi = m - 1
        return lo

    def trade(self, n, exit_slot, min_sol):
        """Gross leg for a signal at n, entry end of n+1, exit end of exit_slot. None = skip, 'cens' = censored."""
        a = self.at(n)
        if a is None or a[1] < min_sol:
            return None
        floor = 0.5 * a[1]
        if self.pull_rel is not None:
            last = self.slots[self._le(n)]
            t_n = self.t_of[last]
            if t_n < self.pull_rel <= t_n + 0.4 * (exit_slot - last) + 1.0:
                self.trap_kind["pulled_ts"] += 1
                return "trap"
        j = bisect.bisect_right(self.rows, (n, float("inf")))
        for s, sol in self.rows[j:]:
            if s > exit_slot:
                break
            if sol <= floor:
                self.trap_kind["sol<=50%"] += 1
                return "trap"
        if exit_slot > self.slots[-1]:
            # no swap after the last captured one: if the record covers the whole window and the exit time is still
            # inside it, nothing traded (price flat at the last swap); otherwise we can't see the exit
            last = self.slots[self._le(n)]
            t_exit = self.t_of[last] + 0.4 * (exit_slot - last)
            if not (self.complete and t_exit <= self.window - 2):
                return "cens"
        e, x = self.at(n + 1), self.at(exit_slot)
        return (x[0] / e[0], e[1], x[1])


def sized(leg, frac, cost):
    if leg == "trap":
        return -1.0
    g, se, sx = leg
    if not frac:
        return g - 1 - cost
    return max(-1.0, min(g / ((1 + frac) * (1 + frac * se * g / sx)) - 1.0 - cost, 10.0))


def stat(xs):
    if not xs:
        return "n     0"
    return (f"n {len(xs):5d}  mean {100*sum(xs)/len(xs):+6.2f}%  med {100*med(xs):+6.2f}%  "
            f"win {100*sum(x > 0 for x in xs)/len(xs):3.0f}%")


def fifo_pnl(pools, bots, fee=0.001):
    """Realised SOL and trip count per bot over these pools (FIFO, token matched)."""
    real, trips = Counter(), Counter()
    for P in pools:
        lots = defaultdict(deque)
        for s in P.slots:
            for t in P.by[s]:
                p = t[2]
                if p not in bots:
                    continue
                if t[4] > 0:
                    lots[p].append([-t[3], t[4] * (1 + fee)])
                    continue
                tok, got = t[3], -t[4] * (1 - fee)
                while tok > 1e-9 and lots[p]:
                    lot = lots[p][0]
                    take = min(tok, lot[0])
                    cost = lot[1] * take / lot[0]
                    real[p] += got * take / t[3] - cost
                    trips[p] += 1
                    lot[0] -= take
                    lot[1] -= cost
                    tok -= take
                    if lot[0] <= 1e-9:
                        lots[p].popleft()
    return real, trips


def run_signals(P, sigs, holds, mirror_of, min_sol):
    """sigs = sorted signal slots in one pool; returns {exit_label: [(leg, pool, slot)]} with one position at a time."""
    out = defaultdict(list)
    cens = Counter()
    labels = [str(h) for h in holds] + (["mirror"] if mirror_of is not None else [])
    for lab in labels:
        busy_until = -1
        for n in sigs:
            if n <= busy_until:
                continue
            if lab == "mirror":
                ex = min(mirror_of.get(n, n + 1 + max(holds)), n + 1 + max(holds))
            else:
                ex = n + 1 + int(lab)
            leg = P.trade(n, ex, min_sol)
            if leg is None:
                continue
            if leg == "cens":
                cens[lab] += 1
                continue
            out[lab].append((leg, P.pid, n))
            busy_until = ex
    return out, cens


def report(title, res, cens, fracs, cost, days, n_pools):
    print(f"\n{title}")
    for lab, rows in res.items():
        line = [f"  exit {lab:>6}"]
        for f in fracs:
            line.append(f"{f*100:.1f}%: " + stat([sized(l, f, cost) for l, _, _ in rows]))
        print("  |  ".join(line) + f"  cens {cens[lab]}")
        f = fracs[1] if len(fracs) > 1 else fracs[0]
        hs = {h: [sized(l, f, cost) for l, p, _ in rows if half_of(p) == h] for h in "AB"}
        print(f"           at {f*100:.1f}%: half A {stat(hs['A'])}  |  half B {stat(hs['B'])}  |  "
              f"fires/day {len(rows)/max(days,1e-9):.1f}  per pool {len(rows)/max(n_pools,1):.2f} "
              f"(x958/day = {958*len(rows)/max(n_pools,1):.0f}/day)")


def age_b(a):
    return "0-30s" if a < 30 else "30-60s" if a < 60 else "60-120s" if a < 120 else "120s+"


def move_b(m):
    if m is None:
        return "n/a"
    for lo, lab in ((-0.2, "<=-20%"), (-0.05, "-20..-5%"), (0.05, "-5..+5%"), (0.2, "+5..+20%")):
        if m <= lo:
            return lab
    return ">+20%"


def new_b(k):
    return "new 0" if k == 0 else "new 1-2" if k <= 2 else "new 3+"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("flows", nargs="+")
    ap.add_argument("--holds", default="20,30,40")
    ap.add_argument("--fracs", default="0,0.003,0.005")
    ap.add_argument("--cost-pct", type=float, default=1.0)
    ap.add_argument("--min-sol", type=float, default=20.0)
    ap.add_argument("--bot-pools", type=int, default=5)
    ap.add_argument("--top-bots", type=int, default=50)
    ap.add_argument("--min-trips", type=int, default=5)
    ap.add_argument("--min-n", type=int, default=30)
    ap.add_argument("--sol-usd", type=float, default=57.0)
    ap.add_argument("--pulled", help="json {pool: pulled_ts} from watch.db (step 17b): scorer LP pulls count as -100%%")
    ap.add_argument("--pools-day", type=float, default=958.0, help="hand-made pumpswap pools/day (capacity.out)")
    a = ap.parse_args()
    holds = [int(x) for x in a.holds.split(",")]
    fracs = [float(x) for x in a.fracs.split(",")]
    cost = a.cost_pct / 100
    raw = load(a.flows)
    pools = sorted((Pool(k, v) for k, v in raw.items()), key=lambda P: P.ct)
    if a.pulled:
        pulled = json.load(open(a.pulled))
        npl = 0
        for P in pools:
            ts_ = pulled.get(P.pid)
            if ts_ and P.ct:
                P.pull_rel = float(ts_) - P.ct
                npl += 1
        print(f"pulled_ts loaded: {len(pulled)} pools in file, {npl} match this flows file "
              f"({sum(1 for P in pools if P.pull_rel is not None and P.pull_rel <= P.window)} pulled inside the window)")
    if not any(P.ct for P in pools):
        print("WARNING: no create_ts in the file, so the early/late split is file order, not time, and fires/day "
              "can't be computed")
    mid = len(pools) // 2
    halves = {"early": pools[:mid], "late": pools[mid:]}

    def span_days(ps):
        if not ps:
            return 0
        return max(1 / 24, (max(P.ct for P in ps) - min(P.ct for P in ps)) / 86400)

    print(f"pools {len(pools)}: early {mid} ({span_days(halves['early']):.1f} d), late {len(pools)-mid} "
          f"({span_days(halves['late']):.1f} d); holds {holds}, sizes {fracs} of pool SOL, cost {a.cost_pct}% "
          f"round trip, trap <= 50% SOL, min SOL {a.min_sol}, signal at N -> enter end of N+1")

    # ---------- A. wallet copy ----------
    chosen_by = {}
    for train, test in (("early", "late"), ("late", "early")):
        pools_of = defaultdict(set)
        for P in halves[train]:
            for s in P.slots:
                for t in P.by[s]:
                    pools_of[t[2]].add(P.pid)
        bots = {w for w, ps in pools_of.items() if len(ps) >= a.bot_pools}
        real, trips = fifo_pnl(halves[train], bots)
        good = [w for w in sorted(bots, key=lambda w: -real[w]) if real[w] > 0 and trips[w] >= a.min_trips][:a.top_bots]
        chosen_by[train] = set(good)
        print(f"\n=== A. wallet copy: train {train} ({len(bots)} bots, {sum(real[w] > 0 for w in bots)} profitable), "
              f"follow top {len(good)} (realised {sum(real[w] for w in good):+.1f} SOL in train) in {test} ===")
        for lab, follow, ps in (("chosen bots, TEST half", set(good), halves[test]),
                                ("chosen bots, TRAIN half (in-sample, optimistic)", set(good), halves[train]),
                                ("control: every bot buy, TEST half", bots, halves[test])):
            res, cens = defaultdict(list), Counter()
            npools = 0
            for P in ps:
                sigs, mirror = [], {}
                sells = defaultdict(list)
                for s in P.slots:
                    for t in P.by[s]:
                        if t[4] < 0 and t[2] in follow:
                            sells[t[2]].append(s)
                for s in P.slots:
                    for t in P.by[s]:
                        if t[2] in follow and t[4] > 0:
                            sigs.append(s)
                            sl = sells.get(t[2], [])
                            j = bisect.bisect_right(sl, s)
                            if j < len(sl):
                                mirror[s] = sl[j] + 1
                            break
                if not sigs:
                    continue
                npools += 1
                r, c = run_signals(P, sorted(set(sigs)), holds, mirror, a.min_sol)
                for k, v in r.items():
                    res[k] += v
                cens.update(c)
            report(f"{lab}: {npools} pools with a signal", res, cens, fracs, cost, span_days(ps), len(ps))

    # ---------- B. entry conditions ----------
    seen_pools = Counter()
    feats = {}          # (pid, slot) -> (age, move, new)
    for P in pools:     # time order: a payer's earlier-pool count is causal
        first_here = set()
        new_slots = []
        for s in P.slots:
            k = 0
            for t in P.by[s]:
                if t[2] not in first_here:
                    first_here.add(t[2])
                    if t[4] > 0 and seen_pools[t[2]] <= 1:
                        k += 1
            new_slots.append((s, k))
        for i, (s, _) in enumerate(new_slots):
            k10 = sum(k for x, k in new_slots[max(0, i - 15):i + 1] if x > s - 10)
            ref = P.at(s - 10)
            mv = P.px[s] / ref[0] - 1 if ref else None
            feats[(P.pid, s)] = (age_b(P.t_of[s] - P.t0), move_b(mv), new_b(k10))
        for w in first_here:
            seen_pools[w] += 1

    allbots = set()
    pools_of = defaultdict(set)
    for P in pools:
        for s in P.slots:
            for t in P.by[s]:
                pools_of[t[2]].add(P.pid)
    allbots = {w for w, ps in pools_of.items() if len(ps) >= a.bot_pools}
    winners = chosen_by["early"] | chosen_by["late"]
    print("\n=== B. where do the chosen (profitable) bots buy, vs all bot buys? share of buys per bucket ===")
    for j, name in ((0, "pool age"), (1, "move last 10 slots"), (2, "new-wallet buys last 10 slots")):
        cw, ca = Counter(), Counter()
        for P in pools:
            for s in P.slots:
                for t in P.by[s]:
                    if t[4] > 0 and t[2] in allbots:
                        b = feats[(P.pid, s)][j]
                        ca[b] += 1
                        if t[2] in winners:
                            cw[b] += 1
        tw, ta = sum(cw.values()) or 1, sum(ca.values()) or 1
        print(f"  {name}: " + ", ".join(f"{b} {100*cw[b]/tw:.0f}% vs {100*ca[b]/ta:.0f}%" for b in sorted(ca)))

    f = fracs[1] if len(fracs) > 1 else fracs[0]
    print(f"\n=== B. every slot in a bucket traded (one position per pool), at {f*100:.1f}% of pool SOL, "
          f"early half vs late half; ok = both halves median > 0 and n >= {a.min_n} ===")
    for h in holds:
        rows = defaultdict(lambda: {"early": [], "late": []})
        for hn, ps in halves.items():
            for P in ps:
                by_bucket = defaultdict(list)
                for s in P.slots:
                    by_bucket[feats[(P.pid, s)]].append(s)
                for bk, sigs in by_bucket.items():
                    r, _ = run_signals(P, sigs, [h], None, a.min_sol)
                    rows[bk][hn] += [sized(l, f, cost) for l, _, _ in r[str(h)]]
        ranked = sorted(rows.items(), key=lambda kv: -med(kv[1]["early"]) if len(kv[1]["early"]) >= a.min_n else 9)
        print(f"  hold {h}: top 12 buckets by early-half median (n >= {a.min_n})")
        for bk, d in ranked[:12]:
            ok = (len(d["early"]) >= a.min_n and len(d["late"]) >= a.min_n and med(d["early"]) > 0 and med(d["late"]) > 0)
            print(f"    {' / '.join(bk):34} early {stat(d['early'])}  |  late {stat(d['late'])}  {'OK' if ok else ''}")
        allr = [x for d in rows.values() for x in d["early"] + d["late"]]
        print(f"    every slot, any bucket: {stat(allr)}")

    # ---------- C. the reserves-only rule (what a live trigger on the vault feed can see) ----------
    days_all = span_days(pools)
    print(f"\n=== C. reserves-only rules (no wallets): sample {len(pools)} pools over {days_all:.1f} d of create_ts; "
          f"market scale = fires per pool x {a.pools_day:g} pools/day; SOL ${a.sol_usd:g} ===")
    print("  cens = exit after the captured data (dropped); 'cens as -100%' = mean if every dropped trade were a total loss")
    rules = (("age<=30s, move10 +5..+20%", lambda age, mv: age <= 30 and mv is not None and 0.05 < mv <= 0.2),
             ("age<=60s, move10 +5..+20%", lambda age, mv: age <= 60 and mv is not None and 0.05 < mv <= 0.2),
             ("age<=30s, move10 +5..+10%", lambda age, mv: age <= 30 and mv is not None and 0.05 < mv <= 0.1),
             ("age<=30s, move10 +10..+20%", lambda age, mv: age <= 30 and mv is not None and 0.1 < mv <= 0.2),
             ("control: age<=30s, any move", lambda age, mv: age <= 30))
    early_ids = {P.pid for P in halves["early"]}
    for name, rule in rules:
        for P in pools:
            P.trap_kind.clear()
        print(f"\n  {name}")
        for h in holds:
            res, cens, n_entry_sol = [], 0, []
            for P in pools:
                sigs = []
                for s in P.slots:
                    ref = P.at(s - 10)
                    mv = P.px[s] / ref[0] - 1 if ref else None
                    if rule(P.t_of[s], mv):
                        sigs.append(s)
                if not sigs:
                    continue
                r, c = run_signals(P, sigs, [h], None, a.min_sol)
                cens += c[str(h)]
                for leg, pid, n in r[str(h)]:
                    res.append((leg, pid, P.at(n)[1]))
            tk = Counter()
            for P in pools:
                tk.update(P.trap_kind)
                P.trap_kind.clear()
            print(f"    hold {h:2d}: cens {cens}  trap source (all trades tried): {dict(tk)}")
            for f in fracs:
                rets = [sized(l, f, cost) for l, _, _ in res]
                if not rets:
                    continue
                worst = (sum(rets) - cens) / (len(rets) + cens)
                te = [sized(l, f, cost) for l, p, _ in res if p in early_ids]
                tl = [sized(l, f, cost) for l, p, _ in res if p not in early_ids]
                ha = [sized(l, f, cost) for l, p, _ in res if half_of(p) == "A"]
                hb = [sized(l, f, cost) for l, p, _ in res if half_of(p) == "B"]
                traps = sum(l == "trap" for l, _, _ in res)
                ex = [sized(l, f, cost) for l, _, _ in res if l != "trap"]
                line = (f"      {f*100:.1f}%: {stat(rets)}  traps {traps} ({100*traps/len(res):.1f}%), mean ex-traps "
                        f"{100*sum(ex)/max(len(ex),1):+.2f}%  cens as -100%: mean {100*worst:+.2f}%")
                if f:
                    sol_trade = sum(f * se for _, _, se in res) / len(res)
                    pnl = sum(r_ * f * se for r_, (_, _, se) in zip(rets, res))
                    per_pool = len(res) / len(pools)
                    mkt = per_pool * a.pools_day * pnl / len(res)
                    line += (f"\n             size {sol_trade:.3f} SOL/trade, P&L {pnl:+.2f} SOL in sample "
                             f"({pnl/max(days_all,1e-9):+.2f}/day); market ~{per_pool*a.pools_day:.0f} fires/day "
                             f"-> {mkt:+.2f} SOL/day = ${mkt*a.sol_usd:+,.0f}/day")
                print(line)
                if f == fracs[1 if len(fracs) > 1 else 0]:
                    print(f"             time halves: early {stat(te)} | late {stat(tl)}\n"
                          f"             hash halves: A {stat(ha)} | B {stat(hb)}")


if __name__ == "__main__":
    main()
