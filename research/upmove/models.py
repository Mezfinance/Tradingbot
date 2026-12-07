"""Up-move predictor hunt, step 3 (12-07): gradient-boosted trees + rule mining on the step-2 table, strict walk-forward
in time with shuffled-label controls. Read only, no API; runs on the Mac (numpy + scikit-learn).

Specs (hold, size): default 2%, 1% and 0.5% of pool SOL (2% = Jerome's trade size, 12-07) at holds 2, 3 and 4.
Per spec the target is the sized net return (1% fee, constant-product impact at that size, rugs -100%), clipped to
[-0.3, +0.3] for the fit; SOL per trade = return x size x pool SOL - --fixed-sol (0.0025 direct send).

Walk-forward: pools sorted by create_ts and dealt into --blocks equal time blocks; for k = 1..blocks-1 the model is
fit on every block before k and tested on block k (expanding window, never a future pool in training). Rows of one
pool are always in the same block. Every fit has a twin on SHUFFLED labels (the training returns permuted across
rows); the real model must beat its shuffle twin, else the 'edge' is selection noise.

Picks on each test block: (a) top 10/5/2/1/0.5% of the test rows by score, with the cut set on the TRAINING scores;
(b) EV rule: predicted SOL/trade > 0 (predicted return x size x pool SOL - fixed). One position at a time per pool
(a buy at N+1 must land after the previous sell). Per block and in total: trades/pool, mean / median return, win %,
SOL/trade, SOL/pool, $/day at --pools-day x --sol-usd, and the share of the perfect-hindsight ceiling (best
non-overlapping set of net-positive trades per pool, as research/tenx/ceiling180.py) that the picks capture.

PASS for a spec = the best cut is net-positive (after the fixed cost) in EVERY test block, and its total beats the
shuffle twin. Then: permutation importance of the top features on the last block, and rule mining: a shallow
regression tree (depth --tree-depth, big leaves) fit on all but the last block, leaves ranked by training SOL/trade,
printed as readable rules with their out-of-sample result on the last block.
Untouched pools, mid-to-mid: a hypothesis generator only (CLAUDE.md conventions).

    pip install scikit-learn      # once, inside .venv
    python research/upmove/models.py --table table.npz > models.out
    python research/upmove/models.py --table table.npz --target cls > models_cls.out   # classifier twin
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "tenx"))
sys.path.insert(0, os.path.join(HERE, "..", ".."))
import build_table as bt  # noqa: E402
from ceiling180 import best_schedule  # noqa: E402

CUTS = (10, 5, 2, 1, 0.5)
CLIP = 0.3


def load(path):
    z = np.load(path, allow_pickle=False)
    return {k: z[k] for k in z.files}


def blocks_of(t, k):
    """Block index per row: pools sorted by create_ts, dealt into k equal consecutive blocks."""
    pc = {}
    for p, c in zip(t["pool"], t["create_ts"]):
        pc.setdefault(int(p), float(c))
    order = sorted(pc, key=lambda p: (pc[p], p))
    blk = {p: min(k - 1, i * k // len(order)) for i, p in enumerate(order)}
    return np.array([blk[int(p)] for p in t["pool"]], dtype=np.int16), order, pc


def take(idx, pool, slot, hold):
    """One position at a time per pool, in slot order: keep rows whose buy (N+1) lands after the last sell."""
    busy, keep = {}, []
    for j in idx[np.lexsort((slot[idx], pool[idx]))]:
        p, n = int(pool[j]), int(slot[j])
        if n + 1 <= busy.get(p, -1):
            continue
        busy[p] = n + 1 + hold
        keep.append(j)
    return np.asarray(keep, dtype=np.int64)


def oracle_sol(idx, pool, slot, sol_net, hold):
    """Perfect-hindsight SOL: best non-overlapping net-positive trades per pool (weighted interval scheduling)."""
    per = {}
    for j in idx:
        if sol_net[j] > 0:
            per.setdefault(int(pool[j]), []).append((int(slot[j]) + 1, int(slot[j]) + 1 + hold, float(sol_net[j]),
                                                     0.0, 0.0))
    return sum(x[2] for v in per.values() for x in best_schedule(v))


def make_model(seed, max_iter, target="reg"):
    from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor
    if target == "cls":
        return HistGradientBoostingClassifier(learning_rate=0.05, max_iter=max_iter, max_leaf_nodes=63,
                                              min_samples_leaf=400, l2_regularization=1.0, early_stopping=False,
                                              random_state=seed)
    return HistGradientBoostingRegressor(loss="squared_error", learning_rate=0.05, max_iter=max_iter,
                                         max_leaf_nodes=63, min_samples_leaf=400, l2_regularization=1.0,
                                         early_stopping=False, random_state=seed)


def line(label, r, sol, n_pools, a):
    if len(r) == 0:
        return f"    {label:10} n      0"
    per = sol.sum() / max(n_pools, 1)
    return (f"    {label:10} n {len(r):7d} {len(r) / max(n_pools, 1):5.2f}/pool  mean {100 * r.mean():+6.2f}%  "
            f"med {100 * np.median(r):+6.2f}%  win {100 * np.mean(r > 0):3.0f}%  SOL/tr {sol.mean():+.4f}  "
            f"SOL/pool {per:+.4f} -> ${per * a.pools_day * a.sol_usd:+,.0f}/day")


def run_spec(t, hold, frac, blk, a, X):
    r = bt.returns(t, hold, frac, t["sol0"])
    ok = ~np.isnan(r)
    sol_net = r * frac * t["sol0"] - a.fixed_sol
    y = np.clip(np.nan_to_num(r, nan=0.0), -CLIP, CLIP)
    if a.target == "cls":
        y = (np.nan_to_num(sol_net, nan=-1.0) > 0).astype(np.int8)     # label: net-positive after the fixed cost
    pool, slot = t["pool"], t["slot"]
    print("\n" + "=" * 110)
    print(f"SPEC hold {hold}  size {100 * frac:g}% of pool SOL  (1% fee, impact, rugs -100%, fixed {a.fixed_sol:g} SOL)"
          f"  model: {'classifier P(net SOL > 0)' if a.target == 'cls' else 'regression on the clipped return'}")
    print(f"  all rows: n {int(ok.sum())}  mean {100 * np.nanmean(r):+.2f}%  win {100 * np.mean(r[ok] > 0):.1f}%  "
          f"net-positive after fixed {100 * np.mean(sol_net[ok] > 0):.2f}%")
    tot = {"real": {c: [] for c in list(CUTS) + ["EV"]}, "shuf": {c: [] for c in list(CUTS) + ["EV"]}}
    blk_ok = {c: [] for c in list(CUTS) + ["EV"]}
    orc_tot, pools_tot = 0.0, 0
    rng = np.random.default_rng(a.seed)
    last_model = None
    for k in range(1, a.blocks):
        tr = ok & (blk < k)
        te = ok & (blk == k)
        tr_idx = np.where(tr)[0]
        if len(tr_idx) > a.max_train:
            tr_idx = np.sort(rng.choice(tr_idx, a.max_train, replace=False))
        te_idx = np.where(te)[0]
        n_pools = len(np.unique(pool[te_idx]))
        if len(te_idx) == 0 or len(tr_idx) < 1000:
            continue
        orc = oracle_sol(te_idx, pool, slot, sol_net, hold)
        orc_tot += orc
        pools_tot += n_pools
        print(f"\n  block {k}: train {len(tr_idx)} rows (blocks < {k}), test {len(te_idx)} rows / {n_pools} pools; "
              f"ceiling {orc / max(n_pools, 1):.4f} SOL/pool -> ${orc / max(n_pools, 1) * a.pools_day * a.sol_usd:,.0f}/day")
        t0 = time.time()
        for kind in ("real", "shuf"):
            yy = y[tr_idx] if kind == "real" else rng.permutation(y[tr_idx])
            if a.target == "cls" and len(np.unique(yy)) < 2:
                print("    one-class training labels: skipped")
                break
            m = make_model(a.seed + k, a.max_iter, a.target).fit(X[tr_idx], yy)
            pred = (lambda Z: m.predict_proba(Z)[:, 1]) if a.target == "cls" else m.predict
            s_tr, s_te = pred(X[tr_idx]), pred(X[te_idx])
            if kind == "real":
                last_model = (pred, tr_idx, te_idx)
            for c in CUTS:
                thr = np.quantile(s_tr, 1 - c / 100)
                picks = take(te_idx[s_te >= thr], pool, slot, hold)
                tot[kind][c].append((r[picks], sol_net[picks], n_pools))
                if kind == "real":
                    blk_ok[c].append(sol_net[picks].sum() > 0 if len(picks) else False)
                    print(line(f"top {c:g}%", r[picks], sol_net[picks], n_pools, a)
                          + f"  ceiling share {100 * sol_net[picks].sum() / orc if orc else 0:+5.1f}%")
            if a.target == "cls":          # EV from P(win): p x mean winning SOL - (1-p) x mean losing SOL (train)
                wv = sol_net[tr_idx]
                gain = wv[wv > 0].mean() if (wv > 0).any() else 0.0
                loss = -wv[wv <= 0].mean() if (wv <= 0).any() else 0.0
                ev = s_te * gain - (1 - s_te) * loss
            else:
                ev = s_te * frac * t["sol0"][te_idx] - a.fixed_sol
            picks = take(te_idx[ev > 0], pool, slot, hold)
            tot[kind]["EV"].append((r[picks], sol_net[picks], n_pools))
            if kind == "real":
                blk_ok["EV"].append(sol_net[picks].sum() > 0 if len(picks) else False)
                print(line("EV > 0", r[picks], sol_net[picks], n_pools, a)
                      + f"  ceiling share {100 * sol_net[picks].sum() / orc if orc else 0:+5.1f}%")
            else:
                best = max(list(CUTS) + ["EV"], key=lambda c: sum(x[1].sum() for x in tot["shuf"][c][-1:]))
                rr, ss, npl = tot["shuf"][best][-1]
                print(line(f"SHUF {best if best == 'EV' else f'{best:g}%'}", rr, ss, npl, a) + "  (best shuffled cut)")
        print(f"    ({time.time() - t0:.0f} s)")
    print(f"\n  TOTAL over test blocks ({pools_tot} pools; ceiling {orc_tot / max(pools_tot, 1):.4f} SOL/pool -> "
          f"${orc_tot / max(pools_tot, 1) * a.pools_day * a.sol_usd:,.0f}/day)")
    verdict, best_c, best_sol = "FAIL", None, -1e9
    for c in list(CUTS) + ["EV"]:
        label = "EV > 0" if c == "EV" else f"top {c:g}%"
        out = []
        for kind in ("real", "shuf"):
            rr = np.concatenate([x[0] for x in tot[kind][c]]) if tot[kind][c] else np.array([])
            ss = np.concatenate([x[1] for x in tot[kind][c]]) if tot[kind][c] else np.array([])
            out.append((rr, ss))
        (rr, ss), (r2, s2) = out
        allpos = all(blk_ok[c]) and len(blk_ok[c]) > 0
        beats = ss.sum() > s2.sum()
        tag = "PASS" if allpos and beats and ss.sum() > 0 else ""
        print(line(label, rr, ss, pools_tot, a) + f"  ceiling share {100 * ss.sum() / orc_tot if orc_tot else 0:+5.1f}%"
              f"  blocks+ {sum(blk_ok[c])}/{len(blk_ok[c])}  shuffle SOL {s2.sum():+.2f} vs {ss.sum():+.2f}  {tag}")
        if tag and ss.sum() > best_sol:
            verdict, best_c, best_sol = "PASS", label, ss.sum()
    print(f"  VERDICT hold {hold} size {100 * frac:g}%: {verdict}" + (f" (best: {best_c})" if best_c else ""))
    return last_model, r, sol_net, ok, verdict


def importance(model_pack, X, r_target, feats, a, top=20):
    pred, _tr, te = model_pack
    rng = np.random.default_rng(a.seed)
    idx = te if len(te) <= 200_000 else np.sort(rng.choice(te, 200_000, replace=False))
    base = np.corrcoef(pred(X[idx]), r_target[idx])[0, 1]
    print(f"\n  permutation importance on the last test block (drop in corr(score, return); base {base:+.4f}):")
    res = []
    for j, f in enumerate(feats):
        Xp = X[idx].copy()
        Xp[:, j] = rng.permutation(Xp[:, j])
        res.append((f, base - np.corrcoef(pred(Xp), r_target[idx])[0, 1]))
    for f, d in sorted(res, key=lambda x: -x[1])[:top]:
        print(f"    {f:20} {d:+.4f}")


def rules(t, X, feats, r, sol_net, ok, blk, hold, frac, a):
    from sklearn.tree import DecisionTreeRegressor
    k = a.blocks - 1
    tr, te = np.where(ok & (blk < k))[0], np.where(ok & (blk == k))[0]
    if len(tr) < 5000 or len(te) == 0:
        return
    tree = DecisionTreeRegressor(max_depth=a.tree_depth, min_samples_leaf=max(2000, len(tr) // 300),
                                 random_state=a.seed).fit(X[tr], np.clip(r[tr], -CLIP, CLIP))
    leaf_tr, leaf_te = tree.apply(X[tr]), tree.apply(X[te])
    T = tree.tree_
    paths = {}

    def walk(node, conds):
        if T.children_left[node] == -1:
            paths[node] = conds
            return
        f, th = feats[T.feature[node]], T.threshold[node]
        walk(T.children_left[node], conds + [f"{f} <= {th:.4g}"])
        walk(T.children_right[node], conds + [f"{f} > {th:.4g}"])
    walk(0, [])
    n_pools = len(np.unique(t["pool"][te]))
    rows = []
    for leaf, conds in paths.items():
        mtr, mte = tr[leaf_tr == leaf], te[leaf_te == leaf]
        rows.append((sol_net[mtr].mean() if len(mtr) else -9, conds, mtr, mte))
    rows.sort(key=lambda x: -x[0])
    print(f"\n  RULES (depth-{a.tree_depth} tree fit on blocks < {k}, tested on block {k}; leaves by training SOL/trade):")
    for s_tr, conds, mtr, mte in rows[: a.top_rules]:
        picks = take(mte, t["pool"], t["slot"], hold)
        print(f"    IF {' AND '.join(conds)}")
        print(f"      train n {len(mtr):7d} mean {100 * r[mtr].mean():+6.2f}% SOL/tr {s_tr:+.4f}")
        print("  " + line("test", r[picks], sol_net[picks], n_pools, a))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--table", required=True)
    ap.add_argument("--specs", default="3:0.02,2:0.02,4:0.02,3:0.01,4:0.01,3:0.005",
                    help="comma list hold:size (default 2%% first: Jerome's size)")
    ap.add_argument("--blocks", type=int, default=5)
    ap.add_argument("--fixed-sol", type=float, default=0.0025)
    ap.add_argument("--pools-day", type=float, default=958.0)
    ap.add_argument("--sol-usd", type=float, default=57.0)
    ap.add_argument("--max-train", type=int, default=800_000, help="row cap per fit (random subsample)")
    ap.add_argument("--max-iter", type=int, default=300)
    ap.add_argument("--tree-depth", type=int, default=4)
    ap.add_argument("--top-rules", type=int, default=6)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--target", choices=("reg", "cls"), default="reg",
                    help="reg = regression on the clipped sized return; cls = classifier on net SOL > 0")
    a = ap.parse_args(argv)
    t = load(a.table)
    X = t["X"].astype(np.float32)
    feats = [str(f) for f in t["feats"]]
    blk, order, pc = blocks_of(t, a.blocks)
    print(f"MODELS: {len(X)} rows, {len(order)} pools, {len(feats)} features, {a.blocks} time blocks "
          f"(walk-forward: fit on earlier blocks, test the next; shuffled-label twin per fit)")
    import datetime as dt
    for k in range(a.blocks):
        m = blk == k
        cts = t["create_ts"][m]
        cts = cts[cts > 1.6e9]
        span = (dt.datetime.fromtimestamp(cts.min(), dt.timezone.utc).strftime("%m-%d"),
                dt.datetime.fromtimestamp(cts.max(), dt.timezone.utc).strftime("%m-%d")) if len(cts) else ("?", "?")
        print(f"  block {k}: {int(m.sum())} rows, {len(np.unique(t['pool'][m]))} pools, created {span[0]}..{span[1]}")
    verdicts = []
    for spec in a.specs.split(","):
        h, f = spec.split(":")
        hold, frac = int(h), float(f)
        pack, r, sol_net, ok, v = run_spec(t, hold, frac, blk, a, X)
        verdicts.append((hold, frac, v))
        if pack is not None:
            importance(pack, X, np.nan_to_num(r), feats, a)
        rules(t, X, feats, r, sol_net, ok, blk, hold, frac, a)
        sys.stdout.flush()
    print("\nSUMMARY: " + "  ".join(f"h{h} {100 * f:g}% {v}" for h, f, v in verdicts))


if __name__ == "__main__":
    main()
