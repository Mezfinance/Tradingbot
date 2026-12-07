"""Joint logit gate on every capture we have (12-05, Jerome: "put all of our captures together ... fit a joint logit
gate, how would that look?"). Read only, no API; runs on the Mac (numpy, the repo's flurry_study helpers).

Candidates: every active slot N of every pool in the combined flows files (absmove_lead.Combined: first file holding
a pool wins, capture merges trimmed at the last Helius price). Trade = enter at the front of N+1 (the house
convention, same as the dip studies: price at the end of N), sell `--hold` slots later (3 = Jerome's max; rerun with
--hold 30 for the 20-40 side row), flat 1% round-trip cost. Rugs count: an LP pull or SOL <= 50% of SOL at N in the
hold = -100% (flurry_study pull guard), plus the scorer's pulled_ts (--pulled json {pool: ts}, step 17a/19a) mapped
to a slot as create_ts + 0.4 s/slot (3-slot slack). Pools under --min-sol SOL at N are skipped.
Label y = net return > 0.

Features at N (causal: only data through the end of N; wallet history only from pools created earlier):
  age (s since the pool's first captured slot, 4 bins), log SOL, moves over the last 1 / 3 / 10 slots, |move 1|,
  dip flags (move1 <= -20%, -20..-50%), up 5-20% over 10 slots, active slots in the last 10, buys / sells / new
  buyer wallets in the last 10, retail buyers (<= 1 earlier pool) and bot buyers (>= 5 earlier pools) in the last
  10, buy and sell SOL over the last 10 / pool SOL, biggest buy at N / pool SOL, net sellers at N, clock features
  (up legs among the last 4 price legs; last 4 legs up with gaps within 1 slot).
Model: IRLS logistic with a small ridge (flurry_study._logit_fit) on standardised features.

Validation (the bar: top-decile MEAN > 0 out of sample in every capture file and in the time split):
  * leave-one-capture-out: fit on every other file, score the held-out file, deciles by the TRAINING score cuts;
  * time split: pools by create_ts, fit on the first 60%, test on the last 40%;
  * per decile: n, mean, median, win, traps (mid-to-mid and at --frac of pool SOL with constant-product impact);
  * top cut-offs 10/5/2/1%: trades with one position per pool (busy until N+1+hold), per pool and x --pools-day;
  * coefficients of the fit on everything (z = beta / se).
Untouched pools, mid-to-mid: a hypothesis generator only (CLAUDE.md conventions).

    python research/tenx/joint_gate.py --flows ourflows-ABC-cov.jsonl ourflows-lut.jsonl ourflows.jsonl \
        ourflows-full.jsonl flows-cache.jsonl --pulled pulled_all.json > joint3.out
"""
from __future__ import annotations

import argparse
import bisect
import math
import os
import sys
from collections import Counter, defaultdict

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
from tradingbot import absmove_lead as al  # noqa: E402
from tradingbot import flurry_study as fl  # noqa: E402

FEATS = ["age_0_30", "age_30_60", "age_60_120", "log_sol", "mv1", "mv3", "mv10", "absmv1", "dip20_50", "up5_20_10",
         "act10", "buys10", "sells10", "newb10", "retail10", "bot10", "buyrel10", "sellrel10", "maxbuy_rel",
         "net_sellers", "ups4", "clock4"]


def _clip(x, lo=-0.6, hi=0.6):
    return max(lo, min(hi, x))


def pool_rows(pool, rec, create_ts, prior, pulled_ts, hold, cost, frac, min_sol, rug_floor=None):
    """[(feats list, ret_mid, ret_sized, slot, trap)] for every active slot of one pool.

    rug_floor None = the old rule (LP pull row in the hold, SOL <= 50% of SOL at N, or scorer pulled_ts = -100%).
    rug_floor x (Jerome 12-07, e.g. 0.05) = -100% only when the SOL reserve falls BELOW x * SOL at N anywhere in the
    hold (or a scorer pulled_ts lands in it: no reserves are known for those, so they stay -100%). Otherwise the trade
    exits normally and the SIZED return prices the sell with constant-product maths against the real reserves at
    exit, so a partial pull or a dump shows up as the loss our tokens would really take in the thinner pool. The mid
    return ignores impact (an LP pull leaves the price unchanged), so read the sized column under this rule."""
    flow = fl.slot_flow(rec) if rec else None
    if not flow:
        return [], set()
    slots, pull = flow["slots"], flow["pull_slot"]
    first = slots[0]["slot"]
    if rug_floor is not None:
        pull = None                                # the pull row is judged by the reserves it leaves
    if pulled_ts and create_ts:
        est = first + int((float(pulled_ts) - float(create_ts)) / 0.4)
        if est >= first:
            pull = est if pull is None else min(pull, est)
    sl = [x["slot"] for x in slots]
    px_ = [x["price"] for x in slots]
    sol_cf, last = [], None                       # carry-forward SOL per active slot
    for x in slots:
        if x.get("sol") is not None:
            last = x["sol"]
        sol_cf.append(last)

    def price_at(t):                              # = fl._price_at, O(log n)
        j = bisect.bisect_right(sl, t) - 1
        return px_[j] if j >= 0 else None

    def sol_at(t):                                # = fl._sol_at
        j = bisect.bisect_right(sl, t) - 1
        return sol_cf[j] if j >= 0 else None

    def scalp(i, n, sol0):                        # = fl._scalp(entry_offset=1) with the pull guard on, no pull slot
        exit_p = price_at(n + hold)
        if not exit_p:
            return None
        floor = (1.0 - fl.PULL_DROP_FRAC) * sol0 if rug_floor is None else rug_floor * sol0
        j = i + 1
        while j < len(sl) and sl[j] <= n + hold:
            sj = slots[j].get("sol")
            if sj is not None and (sj <= floor if rug_floor is None else sj < floor):
                return -1.0
            j += 1
        return max(-1.0, min(exit_p / px_[i] - 1.0 - cost, fl.RET_CAP))
    out = []
    seen = set()
    hist = []                      # per slot: (slot, n_buys, n_sells, newb, retail, bot, buy_sol, sell_sol)
    legs = []                      # (slot, sign)
    prev_price = None
    all_buyers = set()
    for i, s in enumerate(slots):
        n = s["slot"]
        buyers = s.get("buyers") or []
        newb = [b for b in buyers if b and b not in seen]
        seen.update(b for b in buyers if b)
        all_buyers.update(b for b in buyers if b)
        retail = sum(1 for b in newb if prior.get(b, 0) <= 1)
        bot = sum(1 for b in set(buyers) if b and prior.get(b, 0) >= 5)
        hist.append((n, s["n_buys"], s["n_sells"], len(newb), retail, bot, s["buy_sol"], s["sell_sol"]))
        if prev_price and s["price"] != prev_price:
            legs.append((n, 1 if s["price"] > prev_price else -1))
        prev_price = s["price"]
        sol = sol_cf[i]
        if not sol or sol < min_sol:
            continue
        # skip a slot whose exit is past the data (no exit price) -- _scalp returns None only for that / skip
        if pull is not None and n < pull <= n + hold + 3:
            r = -1.0                                     # LP pulled in the hold (3-slot slack for pulled_ts)
        else:
            r = scalp(i, n, sol)
        if r is None or (n + hold > slots[-1]["slot"] and r > -0.999):
            continue
        trap = r <= -0.999
        if trap:
            rs = -1.0
        else:
            pe, px = px_[i], price_at(n + hold)
            sx = sol_at(n + hold) or sol
            g = px / pe
            rs = max(-1.0, min(g / ((1 + frac) * (1 + frac * sol * g / sx)) - 1.0 - cost, fl.RET_CAP))
        p_n = s["price"]

        def mv(k):
            p = price_at(n - k)
            return _clip(p_n / p - 1.0) if p else 0.0
        w10 = hist[bisect.bisect_right(sl, n - 10, 0, i + 1):]
        act10 = sum(1 for h in hist[bisect.bisect_left(sl, n - 10, 0, i + 1):i] if (h[1] + h[2]) > 0)
        age = (n - first) * 0.4
        m1, m10 = mv(1), mv(10)
        l4 = legs[-4:]
        ups4 = sum(1 for _, sg in l4 if sg > 0)
        clock = 0.0
        if len(l4) == 4 and ups4 == 4:
            gaps = [l4[j + 1][0] - l4[j][0] for j in range(3)]
            clock = 1.0 if min(gaps) >= 1 and max(gaps) - min(gaps) <= 1 else 0.0
        f = [1.0 if age < 30 else 0.0, 1.0 if 30 <= age < 60 else 0.0, 1.0 if 60 <= age < 120 else 0.0,
             math.log(sol), m1, mv(3), m10, abs(m1), 1.0 if -0.5 < m1 <= -0.2 else 0.0,
             1.0 if 0.05 < m10 <= 0.2 else 0.0, float(act10),
             float(min(sum(h[1] for h in w10), 50)), float(min(sum(h[2] for h in w10), 50)),
             float(min(sum(h[3] for h in w10), 30)), float(min(sum(h[4] for h in w10), 30)),
             float(min(sum(h[5] for h in w10), 30)),
             min(sum(h[6] for h in w10) / sol, 1.0), min(sum(h[7] for h in w10) / sol, 1.0),
             min((s.get("max_buy") or 0.0) / sol, 0.5), 1.0 if s["n_sells"] > s["n_buys"] else 0.0,
             float(ups4), clock]
        out.append((f, r, rs, n, trap))
    return out, all_buyers


def stat(xs):
    if len(xs) == 0:
        return "n      0"
    xs = np.asarray(xs)
    return "n %6d  mean %+6.2f%%  med %+6.2f%%  win %3.0f%%  traps %4.1f%%" % (
        len(xs), 100 * xs.mean(), 100 * np.median(xs), 100 * (xs > 0).mean(), 100 * (xs <= -0.999).mean())


def fit(X, y):
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1.0
    Z = np.hstack([np.ones((len(X), 1)), (X - mu) / sd])
    beta, se, _ = fl._logit_fit(Z, y, ridge=1.0)
    return beta, se, mu, sd  # noqa


def score(model, X):
    beta, _se, mu, sd = model
    return np.hstack([np.ones((len(X), 1)), (X - mu) / sd]) @ beta


def deciles(train_s, test_s, test_r, test_rs, label):
    cuts = np.quantile(train_s, np.linspace(0.1, 0.9, 9))
    d = np.searchsorted(cuts, test_s)
    print(f"  {label}: deciles by training-score cuts (10 = best)")
    for k in range(10):
        m = d == k
        print(f"    D{k+1:2d}  mid {stat(test_r[m])}   sized {stat(test_rs[m])}")
    top = d == 9
    return float(test_rs[top].mean()) if top.any() else float("nan"), int(top.sum())


def top_cuts(train_s, test_s, rows_meta, test_rs, hold, n_pools, pools_day, cuts=(10, 5, 2, 1)):
    for c in cuts:
        thr = np.quantile(train_s, 1 - c / 100)
        idx = np.where(test_s >= thr)[0]
        busy, taken = {}, []
        for j in sorted(idx, key=lambda j: rows_meta[j][1]):
            p, n = rows_meta[j]
            if n <= busy.get(p, -1):
                continue
            busy[p] = n + 1 + hold
            taken.append(j)
        per_pool = len(taken) / max(n_pools, 1)
        print(f"    top {c:>2}% (one position per pool): {stat(test_rs[taken])}  "
              f"{per_pool:.2f}/pool -> ~{per_pool * pools_day:.0f}/day market-wide")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--pulled", help="json {pool: pulled_ts or 0}")
    ap.add_argument("--hold", type=int, default=3)
    ap.add_argument("--cost-pct", type=float, default=1.0)
    ap.add_argument("--frac", type=float, default=0.003)
    ap.add_argument("--min-sol", type=float, default=20.0)
    ap.add_argument("--pools-day", type=float, default=958.0)
    ap.add_argument("--train-frac", type=float, default=0.6)
    ap.add_argument("--rug-floor", type=float, default=None,
                    help="rug = SOL below this fraction of SOL at N in the hold (e.g. 0.05); exits otherwise priced "
                         "on the real exit reserves. Default: the old rule (pull row or SOL <= 50%%)")
    a = ap.parse_args()
    import json
    cost = a.cost_pct / 100
    pulled = json.load(open(a.pulled)) if a.pulled else {}
    fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, a.min_sol
    comb = al.Combined(a.flows)
    metas = sorted(comb.metas, key=lambda m: m.get("create_ts") or 0)
    prior = Counter()
    X, R, RS, Y, meta, grp, ct = [], [], [], [], [], [], []
    npools = Counter()
    for m in metas:
        rec = comb.get(m["pool"])
        if rec is None or not isinstance(rec, dict) or "txs" not in rec:
            continue
        rows, buyers = pool_rows(m["pool"], rec, m.get("create_ts") or rec.get("create_ts"), prior,
                                 pulled.get(m["pool"]), a.hold, cost, a.frac, a.min_sol, a.rug_floor)
        for b in buyers:
            prior[b] += 1
        if not rows:
            continue
        npools[comb.file_of[m["pool"]]] += 1
        X.append(np.asarray([row[0] for row in rows], dtype=np.float64))
        for f, r, rs, n, _trap in rows:
            R.append(r)
            RS.append(rs)
            Y.append(1.0 if r > 0 else 0.0)
            meta.append((m["pool"], n))
            grp.append(comb.file_of[m["pool"]])
            ct.append(m.get("create_ts") or 0)
    X = np.vstack(X) if X else np.zeros((0, len(FEATS)))
    R, RS, Y = np.asarray(R), np.asarray(RS), np.asarray(Y)
    grp, ct = np.asarray(grp), np.asarray(ct)
    print(f"JOINT LOGIT GATE  hold {a.hold}  entry front of N+1  cost {a.cost_pct}%  size {a.frac*100:.1f}% of pool "
          f"SOL  min SOL {a.min_sol:g}  rugs: "
          + ("pull/SOL<=50%" if a.rug_floor is None else
             f"SOL < {a.rug_floor * 100:g}% of SOL at N (else exit priced on the real exit reserves)")
          + f" + pulled_ts ({sum(1 for v in pulled.values() if v)} pulled pools in file)")
    for path, n_all, n_new in comb.per_file:
        print(f"  {os.path.basename(path)}: {n_all} pools, {n_new} new, {npools[path]} with candidates, "
              f"{int((grp == path).sum())} slots")
    print(f"  all candidates: mid {stat(R)}\n                  sized {stat(RS)}")
    if len(X) < 100:
        print("too few candidates")
        return

    verdict = []
    print("\n=== leave-one-capture-out ===")
    for g in sorted(set(grp)):
        te = grp == g
        if te.sum() < 200 or (~te).sum() < 200:
            print(f"  {os.path.basename(g)}: too few slots, skipped")
            continue
        model = fit(X[~te], Y[~te])
        tr_s, te_s = score(model, X[~te]), score(model, X[te])
        mean_top, n_top = deciles(tr_s, te_s, R[te], RS[te], f"held out {os.path.basename(g)}")
        top_cuts(tr_s, te_s, [meta[j] for j in np.where(te)[0]], RS[te], a.hold, npools[g], a.pools_day)
        verdict.append((os.path.basename(g), mean_top, n_top))

    print("\n=== time split (pools by create_ts) ===")
    order = np.argsort(ct, kind="stable")
    pools_sorted = []
    for j in order:
        if not pools_sorted or pools_sorted[-1] != meta[j][0]:
            pools_sorted.append(meta[j][0])
    cut_pool = set(pools_sorted[:int(len(pools_sorted) * a.train_frac)])
    tr = np.array([meta[j][0] in cut_pool for j in range(len(meta))])
    model = fit(X[tr], Y[tr])
    tr_s, te_s = score(model, X[tr]), score(model, X[~tr])
    mean_top, n_top = deciles(tr_s, te_s, R[~tr], RS[~tr], f"train first {a.train_frac:.0%} of pools, test the rest")
    top_cuts(tr_s, te_s, [meta[j] for j in np.where(~tr)[0]], RS[~tr], a.hold,
             len(pools_sorted) - len(cut_pool), a.pools_day)
    verdict.append(("time split", mean_top, n_top))

    print("\n=== fit on everything: coefficients (standardised; z = beta/se) ===")
    beta, se, _mu, _sd = fit(X, Y)
    rows = sorted(zip(FEATS, beta[1:], se[1:]), key=lambda t: -abs(t[1] / t[2]) if t[2] else 0)
    print(f"  intercept {beta[0]:+.3f}   base hit rate {100 * Y.mean():.1f}%")
    for name, b, s in rows:
        print(f"  {name:12} {b:+.3f}  z {b / s if s else 0:+6.1f}")

    print("\n=== verdict: top-decile mean at %.1f%% of pool SOL, out of sample ===" % (100 * a.frac))
    ok = True
    for name, m, n in verdict:
        print(f"  {name:28} n {n:6d}  mean {100 * m:+.2f}%")
        ok = ok and n > 0 and m > 0
    print("  PASS (positive in every held-out capture and the time split)" if ok and verdict else "  FAIL")


if __name__ == "__main__":
    main()
