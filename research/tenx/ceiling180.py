"""Oracle ceiling + entry filter over the first 180 s of every hand-made pool, strict 2-slot hold (12-06, Jerome:
"run a ceiling check throughout the 180 second life of all of handmade pools for 2 slot holds ... and then see if
we can get a filter that picks them"). --hold N (12-06, default 2) reruns it at N-slot holds (Jerome asked for 3
and 4); the 2s below then read N. Read only, no API; runs on the Mac (numpy, the repo's study helpers).

One spec, no sweep:
  * candidates: every active slot N with pool age <= 180 s (0.4 s/slot from the pool's first recorded slot: the
    creation slot in flows-cache, our first captured slot in capture merges) and SOL >= 20 at N;
  * N+1 (what live fills do): buy at the front of N+1 (end-of-N price, house convention), sell lands 2 slots after
    the buy (end-of-N+2 price) = research/tenx/joint_gate.pool_rows with hold 2;
  * same slot (best case): buy inside slot N behind the best tx of the slot (lowest post-tx price in N, or the
    front of N), sell lands 2 slots after the buy (end-of-N+1 price). Intra-slot prices under half of the
    surrounding slot prices are treated as reserve artifacts and skipped;
  * 1% round trip, size 0.5% of pool SOL at entry with constant-product impact on both legs (the 'sized' return;
    'mid' = no impact), rugs -100% (LP pull or SOL <= 50% of entry SOL in the hold, scorer pulled_ts at 0.4 s/slot
    with 3-slot slack);
  * non-overlapping trades per pool: the next buy must land after the previous sell.

Part 1 ORACLE: picks only winning (sized > 0) trades, the set of non-overlapping winners that makes the most SOL
per pool (weighted interval scheduling). Prints winners/pool, mean winner, SOL per pool, x --pools-day (958) =
SOL/day and $/day at --sol-usd, split by age bucket and by file.
Part 2 FILTER (N+1 only; same-slot entry needs the slot's own txs, which a filter can't see before it lands):
joint_gate's 22 causal features at the end of N, IRLS ridge logit on 'sized > 0', pools split by create_ts into
halves, fit on one half / test on the other, both ways; top 10/5/2% by the TRAINING score cuts, one position at a
time per pool; n, mean, median, win, traps, SOL/pool and $/day. PASS = top-10% sized mean > 0 both ways.
Untouched pools, mid-to-mid prices: a hypothesis generator only (CLAUDE.md conventions).

    python research/tenx/ceiling180.py --flows flows-cache.jsonl ourflows-ABC-cov.jsonl ourflows-lut.jsonl \
        ourflows.jsonl ourflows-full.jsonl --pulled pulled_all.json > ceiling180.out

12-07 (up-move predictor hunt, step 1): --fracs 0.002,0.005,0.01 runs every hold at each size (summary row per
hold x size); the oracle block also splits the ceiling by winner size (share of the oracle SOL from +0-1%, 1-2%,
2-5%, 5-10%, 10%+ winners: tells a predictor how big a move it must catch) and by week of pool creation (is the
ceiling stable over time). Real live cost: --fixed-sol 0.0025 (direct send, no Jito).
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import sys
from collections import Counter, defaultdict

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
from tradingbot import absmove_lead as al  # noqa: E402
from tradingbot import flurry_study as fl  # noqa: E402
import joint_gate as jg  # noqa: E402

HOLD = 2
FIXED_SOL = 0.15          # live fixed cost per round trip (dip runner 12-05), on top of COST
COST = 0.01
FRAC = 0.005
MIN_SOL = 20.0
AGE_S = 180.0
SLOT_S = 0.4
PULL_SLACK = 3
AGE_BUCKETS = ((0, 30), (30, 60), (60, 120), (120, 180.01))


def sized(g, frac, sol0, sol_exit, cost):
    """Net return of a buy of frac x pool SOL with constant-product impact on both legs (= joint_gate)."""
    return max(-1.0, min(g / ((1 + frac) * (1 + frac * sol0 * g / sol_exit)) - 1.0 - cost, fl.RET_CAP))


def pull_estimate(flow, create_ts, pulled_ts):
    slots = flow["slots"]
    pull = flow["pull_slot"]
    first = slots[0]["slot"]
    if pulled_ts and create_ts:
        est = first + int((float(pulled_ts) - float(create_ts)) / SLOT_S)
        if est >= first:
            pull = est if pull is None else min(pull, est)
    return pull


def same_slot_rows(rec, flow, pull, hold, cost, frac, min_sol, max_age_slots):
    """[(slot N, mid, sized, sol0)] for a buy inside N behind its best tx, sell landing at N+hold (end of N+hold-1)."""
    slots = flow["slots"]
    sl = [s["slot"] for s in slots]
    px = [s["price"] for s in slots]
    sol_cf, last = [], None
    for s in slots:
        if s.get("sol") is not None:
            last = s["sol"]
        sol_cf.append(last)
    keep = set(sl)                                         # slot_flow dropped artifact slots: skip them here too
    vq = (rec.get("vq") or 0) / 1e9 if fl.USE_VQ else 0.0
    intra = defaultdict(list)                              # slot -> [(price after tx, sol after tx)]
    for r in rec.get("txs") or []:
        n = r[fl._SLOT]
        if n is None or n not in keep or (len(r) > fl._FAILED and bool(r[fl._FAILED])):
            continue
        tok, sol = r[fl._TOKA], r[fl._SOLA]
        if tok and tok > 0 and sol is not None:
            intra[n].append(((float(sol) + vq) / float(tok), float(sol)))
    first, end = sl[0], sl[-1]
    out = []
    for i in range(1, len(slots)):
        n = sl[i]
        if n - first > max_age_slots or n + hold - 1 > end:
            continue
        p_front, sol_front = px[i - 1], sol_cf[i - 1]      # front of N = end of the previous active slot
        exit_j = bisect.bisect_right(sl, n + hold - 1) - 1
        p_exit, sol_exit = px[exit_j], sol_cf[exit_j] or sol_cf[i]
        lo_ok = 0.5 * min(p_front, px[i])
        best = (p_front, sol_front)
        for p, s in intra.get(n, []):
            if p >= lo_ok and p < best[0]:
                best = (p, s)
        p0, sol0 = best
        if not sol0 or sol0 < min_sol or not p_exit:
            continue
        if pull is not None and n <= pull <= n + hold - 1 + PULL_SLACK:
            out.append((n, -1.0, -1.0, sol0))
            continue
        floor = (1.0 - fl.PULL_DROP_FRAC) * sol0
        trap = any(slots[j].get("sol") is not None and slots[j]["sol"] <= floor
                   for j in range(i, exit_j + 1) if sl[j] <= n + hold - 1)
        if trap:
            out.append((n, -1.0, -1.0, sol0))
            continue
        g = p_exit / p0
        out.append((n, max(-1.0, min(g - 1.0 - cost, fl.RET_CAP)), sized(g, frac, sol0, sol_exit, cost), sol0))
    return out


def best_schedule(trades):
    """trades [(buy_slot, sell_slot, sol_profit, ret, age_s)] with profit > 0: max-profit non-overlapping subset
    (a buy must land after the previous sell). Weighted interval scheduling."""
    if not trades:
        return []
    t = sorted(trades, key=lambda x: x[1])
    ends = [x[1] for x in t]
    dp = [0.0] * (len(t) + 1)
    take = [False] * len(t)
    prev = []
    for k, x in enumerate(t):
        p = bisect.bisect_left(ends, x[0])                # trades ending strictly before this buy
        prev.append(p)
        a, b = dp[k], dp[p] + x[2]
        take[k] = b > a
        dp[k + 1] = max(a, b)
    out, k = [], len(t) - 1
    while k >= 0:
        if take[k]:
            out.append(t[k])
            k = prev[k] - 1
        else:
            k -= 1
    return out[::-1]


def stat(xs):
    return jg.stat(xs)


RET_BUCKETS = ((0.0, 0.01), (0.01, 0.02), (0.02, 0.05), (0.05, 0.10), (0.10, float("inf")))
CT_OF = {}                # pool -> create_ts, for the by-week split


def oracle_block(label, per_pool, n_pools, pools_day, sol_usd, by_file):
    """per_pool {pool: [(buy, sell, sol, ret, age)]} chosen winners; n_pools = pools with candidates."""
    picks = [x for v in per_pool.values() for x in v]
    sol = sum(x[2] for x in picks)
    pools_win = sum(1 for v in per_pool.values() if v)
    per = sol / max(n_pools, 1)
    print(f"\n  {label}: {n_pools} pools with candidates, {pools_win} ({100 * pools_win / max(n_pools, 1):.0f}%) "
          f"with a winner")
    if not picks:
        print("    no winners")
        return {"wpp": 0.0, "sol_w": float("nan"), "usd_day": 0.0}
    rets = np.asarray([x[3] for x in picks])
    wsol = np.asarray([x[2] for x in picks])
    print(f"    winners picked {len(picks)} = {len(picks) / max(n_pools, 1):.2f}/pool -> "
          f"~{len(picks) / max(n_pools, 1) * pools_day:.0f}/day market-wide")
    print(f"    mean winner {100 * rets.mean():+.2f}%  median {100 * np.median(rets):+.2f}%  "
          f"mean SOL/winner {wsol.mean():.4f}  median {np.median(wsol):.4f}")
    print(f"    SOL/pool {per:.4f} -> {per * pools_day:.1f} SOL/day = ${per * pools_day * sol_usd:,.0f}/day "
          f"at {pools_day:g} pools/day, SOL ${sol_usd:g}")
    for lo, hi in AGE_BUCKETS:
        sub = [x for x in picks if lo <= x[4] < hi]
        s = sum(x[2] for x in sub)
        print(f"      age {lo:>3}-{int(hi):<3}s: {len(sub):6d} winners  {s:9.2f} SOL  "
              f"({100 * s / sol if sol else 0:4.1f}% of the ceiling)")
    for lo, hi in RET_BUCKETS:
        sub = [x for x in picks if lo <= x[3] < hi]
        s = sum(x[2] for x in sub)
        hs = "+" if hi == float("inf") else f"-{100 * hi:g}%"
        print(f"      winner {100 * lo:>3g}%{hs:<5}: {len(sub):6d} winners ({100 * len(sub) / len(picks):4.1f}%)  "
              f"{s:9.2f} SOL ({100 * s / sol if sol else 0:4.1f}% of the ceiling)")
    pools_wk = defaultdict(set)
    for v in by_file.values():
        for p in v:
            ct = CT_OF.get(p) or 0
            if ct > 1.6e9:
                pools_wk[int(ct // (7 * 86400))].add(p)
    if len(pools_wk) > 1:
        import datetime as _dt
        for wk in sorted(pools_wk):
            pp = pools_wk[wk]
            sub = [x for p in pp for x in per_pool.get(p, [])]
            s = sum(x[2] for x in sub)
            d = _dt.datetime.fromtimestamp(wk * 7 * 86400, _dt.timezone.utc).strftime("%Y-%m-%d")
            print(f"      week of {d}: {len(pp):5d} pools  {len(sub) / len(pp):5.2f} winners/pool  "
                  f"{s / len(pp):.4f} SOL/pool -> ${s / len(pp) * pools_day * sol_usd:,.0f}/day")
    for path, pools in sorted(by_file.items()):
        sub = [x for p in pools for x in per_pool.get(p, [])]
        s = sum(x[2] for x in sub)
        print(f"      {os.path.basename(path):26} {len(pools):5d} pools  {len(sub) / max(len(pools), 1):5.2f} "
              f"winners/pool  {s / max(len(pools), 1):.4f} SOL/pool")
    return {"wpp": len(picks) / max(n_pools, 1), "sol_w": float(wsol.mean()), "usd_day": per * pools_day * sol_usd}


def filter_cuts(train_s, test_s, meta, test_rs, test_sol, n_pools, pools_day, sol_usd, cuts=(10, 5, 2)):
    top10 = None
    for c in cuts:
        thr = np.quantile(train_s, 1 - c / 100)
        idx = np.where(test_s >= thr)[0]
        busy, taken = {}, []
        for j in sorted(idx, key=lambda j: (meta[j][0], meta[j][1])):
            p, n = meta[j]
            if n + 1 <= busy.get(p, -1):                   # buy lands at N+1, must be after the last sell
                continue
            busy[p] = n + 1 + HOLD
            taken.append(j)
        rs = test_rs[taken]
        sol = float((rs * FRAC * test_sol[taken]).sum())
        per = sol / max(n_pools, 1)
        print(f"    top {c:>2}%: sized {stat(rs)}  {len(taken) / max(n_pools, 1):.2f} trades/pool  "
              f"SOL/pool {per:+.4f} -> ${per * pools_day * sol_usd:+,.0f}/day")
        if c == 10:
            prof = rs * FRAC * test_sol[taken]
            top10 = {"mean": float(rs.mean()) if len(rs) else float("nan"), "n": len(taken),
                     "sol_trade": float(prof.mean()) if len(prof) else float("nan"),
                     "net_fixed": float((prof - FIXED_SOL).mean()) if len(prof) else float("nan"),
                     "per_pool": len(taken) / max(n_pools, 1),
                     "net_day_usd": float((prof - FIXED_SOL).sum()) / max(n_pools, 1) * pools_day * sol_usd}
    return top10


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--pulled", help="json {pool: pulled_ts or 0}")
    ap.add_argument("--pools-day", type=float, default=958.0)
    ap.add_argument("--sol-usd", type=float, default=57.0)
    ap.add_argument("--hold", type=int, default=2, help="slots from buy landing to sell landing (default 2)")
    ap.add_argument("--holds", help="comma list, e.g. 2,3,4,6,8,12,20,30,50,100: run each in turn + summary table")
    ap.add_argument("--fixed-sol", type=float, default=0.15, help="live fixed cost per trade in SOL (default 0.15)")
    ap.add_argument("--fracs", help="comma list of sizes as a fraction of pool SOL, e.g. 0.002,0.005,0.01 "
                    "(default 0.005 only)")
    a = ap.parse_args(argv)
    global HOLD, FIXED_SOL, FRAC
    FIXED_SOL = a.fixed_sol
    fracs = [float(x) for x in a.fracs.split(",")] if a.fracs else [FRAC]
    holds = [max(1, int(h)) for h in a.holds.split(",")] if a.holds else [max(1, a.hold)]
    pulled = json.load(open(a.pulled)) if a.pulled else {}
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, MIN_SOL
    try:
        _run(a, holds, fracs, pulled)
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved     # don't leak the study's guards


def _run(a, holds, fracs, pulled):
    global HOLD, FRAC
    comb = al.Combined(a.flows)
    for m in comb.metas:
        CT_OF[m["pool"]] = m.get("create_ts") or 0
    summary = []
    frac0 = FRAC
    try:
        for fr in fracs:
            FRAC = fr
            for h in holds:
                HOLD = h
                if len(holds) > 1 or len(fracs) > 1:
                    print("\n" + "#" * 100 + f"\n# HOLD {h}  SIZE {100 * fr:g}% of pool SOL\n" + "#" * 100)
                r = run_hold(a, comb, pulled)
                r["frac"] = fr
                summary.append((h, r))
                sys.stdout.flush()
    finally:
        HOLD, FRAC = 2, frac0
    if len(summary) > 1:
        print_summary(summary, a)


def print_summary(summary, a):
    print("\n" + "=" * 100)
    print(f"SUMMARY BY HOLD x SIZE (N+1 entry, {COST * 100:g}% fee in every return, live fixed cost "
          f"{FIXED_SOL:g} SOL/trade, SOL ${a.sol_usd:g}, {a.pools_day:g} pools/day)")
    print("  oracle = perfect foresight; filter = out-of-sample top 10%, fit early->test late / fit late->test early")
    print(f"  {'size':>5} {'hold':>4} {'sec':>5} {'cands':>8} {'all mean':>9} | {'orc w/pool':>10} {'SOL/win':>8} {'orc $/day':>10} {'orc-fixed':>10} "
          f"| {'top10 mean A/B':>16} {'SOL/trade A/B':>16} {'net-fixed SOL A/B':>19} {'net $/day A/B':>16}")
    first_ok = None
    for h, r in summary:
        o, f = r["oracle"], r["filter"]
        def pair(k, fmt):
            vals = [x.get(k, float("nan")) if isinstance(x, dict) else float("nan") for x in f] or [float("nan")] * 2
            return "/".join(fmt.format(v) for v in vals)
        fee_ok = all(isinstance(x, dict) and x["mean"] > 0 for x in f) and len(f) == 2
        fix_ok = all(isinstance(x, dict) and x["net_fixed"] > 0 for x in f) and len(f) == 2
        tag = "CLEARS fixed cost" if fix_ok else ("clears fee only" if fee_ok else "")
        if fix_ok and first_ok is None:
            first_ok = h
        print(f"  {100 * r.get('frac', FRAC):>4g}% {h:>4} {h * SLOT_S:>5.1f} {r['n']:>8} {100 * r['all_mean']:>+8.2f}% | {o['wpp']:>10.2f} "
              f"{o['sol_w']:>8.4f} {o['usd_day']:>10,.0f} {o.get('usd_day_fixed', 0):>10,.0f} | {pair('mean', '{:+.2%}'):>16} "
              f"{pair('sol_trade', '{:.4f}'):>16} {pair('net_fixed', '{:+.4f}'):>19} "
              f"{pair('net_day_usd', '{:+,.0f}'):>16}  {tag}")
    print("  first row where the filter's top 10% clears fee AND fixed cost on both halves: "
          + (f"hold {first_ok} slots" if first_ok else "none"))


def run_hold(a, comb, pulled):
    max_age = int(AGE_S / SLOT_S)
    metas = sorted(comb.metas, key=lambda m: m.get("create_ts") or 0)
    prior = Counter()
    win_n1, win_ss = {}, {}
    by_file_n1, by_file_ss = defaultdict(list), defaultdict(list)
    X, RS, SOL, META, CT = [], [], [], [], []
    all_n1, all_ss = [], []
    orc_fixed_sol = 0.0
    for m in metas:
        pool = m["pool"]
        rec = comb.get(pool)
        if rec is None or not isinstance(rec, dict) or "txs" not in rec:
            continue
        create_ts = m.get("create_ts") or rec.get("create_ts")
        flow = fl.slot_flow(rec)
        rows, buyers = jg.pool_rows(pool, rec, create_ts, prior, pulled.get(pool), HOLD, COST, FRAC, MIN_SOL)
        for b in buyers:
            prior[b] += 1
        if not flow:
            continue
        first = flow["slots"][0]["slot"]
        path = comb.file_of[pool]
        # N+1
        cand = []
        rows = [r for r in rows if r[3] - first <= max_age]
        for f, r, rs, n, _trap in rows:
            sol0 = math.exp(f[3])
            all_n1.append(rs)
            X.append(f)
            RS.append(rs)
            SOL.append(sol0)
            META.append((pool, n))
            CT.append(create_ts or 0)
            if rs > 0:
                cand.append((n + 1, n + 1 + HOLD, rs * FRAC * sol0, rs, (n - first) * SLOT_S))
        if rows:
            by_file_n1[path].append(pool)
            win_n1[pool] = best_schedule(cand)
            fx = [(b, e, sol - FIXED_SOL, r_, ag) for b, e, sol, r_, ag in cand if sol > FIXED_SOL]
            orc_fixed_sol += sum(x[2] for x in best_schedule(fx))
        # same slot
        pull = pull_estimate(flow, create_ts, pulled.get(pool))
        ss = same_slot_rows(rec, flow, pull, HOLD, COST, FRAC, MIN_SOL, max_age)
        cand = []
        for n, r, rs, sol0 in ss:
            all_ss.append(rs)
            if rs > 0:
                cand.append((n, n + HOLD, rs * FRAC * sol0, rs, (n - first) * SLOT_S))
        if ss:
            by_file_ss[path].append(pool)
            win_ss[pool] = best_schedule(cand)

    print(f"180-SECOND CEILING  hold {HOLD} slots (sell lands {HOLD} slots after the buy)  cost {COST * 100:g}%  size "
          f"{FRAC * 100:g}% of pool SOL  min SOL {MIN_SOL:g}  age <= {AGE_S:g} s  rugs: pull/SOL<=50% + pulled_ts "
          f"({sum(1 for v in pulled.values() if v)} pulled pools in file)")
    for path, n_all, n_new in comb.per_file:
        print(f"  {os.path.basename(path)}: {n_all} pools, {n_new} new")
    print(f"  every N+1 candidate  sized {stat(all_n1)}")
    print(f"  every same-slot one  sized {stat(all_ss)}")
    print("\n=== part 1: oracle (only winners, best non-overlapping set per pool) ===")
    orc = oracle_block("N+1 entry (live fills)", win_n1, sum(len(v) for v in by_file_n1.values()), a.pools_day,
                 a.sol_usd, by_file_n1)
    oracle_block("same-slot entry (best case)", win_ss, sum(len(v) for v in by_file_ss.values()), a.pools_day,
                 a.sol_usd, by_file_ss)

    print("\n=== part 2: filter at N+1 (features at the end of N, time halves both ways) ===")
    n1_pools = sum(len(v) for v in by_file_n1.values())
    orc["usd_day_fixed"] = orc_fixed_sol / max(n1_pools, 1) * a.pools_day * a.sol_usd
    print(f"    oracle after the {FIXED_SOL:g} SOL fixed cost (only winners making more than it): "
          f"${orc['usd_day_fixed']:,.0f}/day")
    res = {"n": len(all_n1), "all_mean": float(np.mean(all_n1)) if all_n1 else float("nan"), "oracle": orc,
           "filter": []}
    if len(X) < 200:
        print("  too few candidates")
        return res
    X, RS, SOL, CT = np.asarray(X, dtype=np.float64), np.asarray(RS), np.asarray(SOL), np.asarray(CT)
    Y = (RS > 0).astype(np.float64)
    pools_sorted = []
    for j in np.argsort(CT, kind="stable"):
        if not pools_sorted or pools_sorted[-1] != META[j][0]:
            pools_sorted.append(META[j][0])
    early = set(pools_sorted[:len(pools_sorted) // 2])
    is_a = np.array([p in early for p, _ in META])
    print(f"  {len(X)} candidates, base winner rate {100 * Y.mean():.1f}%, halves {is_a.sum()} / {(~is_a).sum()} slots")
    verdict = []
    for name, tr in (("fit early half, test late half", is_a), ("fit late half, test early half", ~is_a)):
        if Y[tr].sum() < 10 or (~tr).sum() < 100:
            print(f"  {name}: too few rows")
            verdict.append(float("nan"))
            res["filter"].append(None)
            continue
        model = jg.fit(X[tr], Y[tr])
        tr_s, te_s = jg.score(model, X[tr]), jg.score(model, X[~tr])
        te_idx = np.where(~tr)[0]
        n_pools = len({META[j][0] for j in te_idx})
        print(f"  {name} ({n_pools} test pools): all test slots sized {stat(RS[~tr])}")
        t10 = filter_cuts(tr_s, te_s, [META[j] for j in te_idx], RS[~tr], SOL[~tr], n_pools,
                          a.pools_day, a.sol_usd)
        res["filter"].append(t10)
        verdict.append(t10["mean"] if t10 else float("nan"))
        if t10:
            print(f"    top 10% per trade: {t10['sol_trade']:+.4f} SOL after the fee, {t10['net_fixed']:+.4f} SOL after "
                  f"the {FIXED_SOL:g} SOL fixed cost -> ${t10['net_day_usd']:+,.0f}/day")
    beta, se, _mu, _sd = jg.fit(X, Y)
    print("  coefficients on everything (standardised; z = beta/se), top 8:")
    for nm, b, s in sorted(zip(jg.FEATS, beta[1:], se[1:]), key=lambda t: -abs(t[1] / t[2]) if t[2] else 0)[:8]:
        print(f"    {nm:12} {b:+.3f}  z {b / s if s else 0:+6.1f}")
    ok = all(v == v and v > 0 for v in verdict)
    print("  verdict: top-10% sized mean " + " / ".join(f"{100 * v:+.2f}%" for v in verdict) +
          ("  PASS (positive both ways)" if ok else "  FAIL"))
    return res


if __name__ == "__main__":
    main()
