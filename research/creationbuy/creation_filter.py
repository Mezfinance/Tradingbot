"""Winner filter for the creation-slot buy (12-06, Jerome: "if we went into every pool of course it's going to lose.
We need a rugs v wins style filter ... check the ceiling if we picked every winner correctly first and then build
the filter"). Read only, no API; Mac (numpy + creation_buy + flurry_study).

Same single spec as creation_buy.py: strict 2-slot hold, 1% round trip, rugs -100%, SOL >= 20 at entry. Two entries:
  N bundle   behind the creator's own slot-C txs (the best a third party can do when the creator bundles).
  N+1        front of C+1 (end-of-C price), where our live fills land.

Part 1, ORACLE CEILING: enter only the pools that won (net > 0), mid-to-mid and at 0.5% of pool SOL (constant-product
impact both legs). Prints winners / share, mean net, SOL made in the sample, SOL per pool seen, and per day at
--pools-day hand-made pools a day (958 = 30-day watch.db count, CLAUDE.md) x --sol-usd.

Part 2, FILTER: IRLS ridge logit (flurry_study._logit_fit) on standardised features known at entry, label = sized net
> 0. Features (fixed list):
  at N bundle (creation tx + creator's slot-C txs only): log seed SOL, log seed tokens, creator bought in C,
    creator buy SOL / seed SOL, creator txs in C, creator's earlier pools in the file, those already LP-pulled
    before this creation (scorer pulled_ts < create_ts; --pulled), UTC hour sin/cos;
  at N+1 adds the rest of slot C: other wallets' buys in C (count, SOL / seed), sells in C, price move in C
    (clipped +-100%), reverted txs in C.
Validation: pools by create_ts, fit on the first half / test the second, and the reverse. Test pools ranked by the
TRAINING score cuts at top 10 / 5 / 2 %; n, mean, median, win, rugs (mid and 0.5% of pool), SOL per test pool and
per day. Verdict PASS only if the top-10% sized mean is > 0 in BOTH directions.
Untouched pools, mid-to-mid: a hypothesis only (CLAUDE.md conventions); tips not priced.

    python research/creationbuy/creation_filter.py --flows ./flows-cache.jsonl --pulled pulled_all.json > cfilter.out
"""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", ".."))
import creation_buy as cb  # noqa: E402
from tradingbot import flurry_study as fl  # noqa: E402

ENTRIES = ("N bundle", "N+1")
CUTS = (10.0, 5.0, 2.0)
F_N = ["log_seed_sol", "log_seed_tok", "creator_bought_C", "creator_buy_rel", "creator_txs_C", "creator_prior",
       "creator_prior_pulled", "hour_sin", "hour_cos"]
F_N1 = F_N + ["other_buys_C", "other_buy_rel", "sells_C", "move_C", "failed_C"]
# what the live creation probe can compute the moment it sees the create_pool shred (12-06, train = serve):
# seed SOL / tokens from the instruction data (tokens in UI units via the mint's decimals) and the UTC hour.
F_CREATE = ["log_seed_sol", "log_seed_tok", "hour_sin", "hour_cos"]
# + creator history (known at the create shred, but the box needs a creator history file to serve it)
F_CREATE_PRIOR = F_CREATE + ["creator_prior", "creator_prior_pulled"]
# fire on the creator's first slot-C buy (entry right behind it): what is known at that moment
F_CBUY = F_CREATE_PRIOR + ["creator_first_buy_rel", "txs_before_creator_buy"]


def features(results, pulled):
    """Adds r['f'] (dict) to each result; creator history only from pools created earlier."""
    by_creator = {}
    for r in sorted(results, key=lambda x: x["ts"]):
        b = r["bundle"]
        seed = b["seed_sol"] or 0.0
        prior = by_creator.get(b["creator"], [])
        hr = (r["ts"] % 86400) / 3600.0
        mv = b["move_C"] if b["move_C"] is not None else 0.0
        r["f"] = {
            "log_seed_sol": math.log1p(max(seed, 0.0)),
            "log_seed_tok": math.log1p(max(b["seed_tok"] or 0.0, 0.0)),
            "creator_bought_C": 1.0 if b["creator_buys_C"] else 0.0,
            "creator_buy_rel": (b["creator_sol_C"] / seed) if seed else 0.0,
            "creator_txs_C": float(b["creator_txs_C"]),
            "creator_prior": math.log1p(len(prior)),
            "creator_prior_pulled": math.log1p(sum(1 for p in prior
                                                   if pulled.get(p) and float(pulled[p]) < r["ts"])),
            "hour_sin": math.sin(2 * math.pi * hr / 24), "hour_cos": math.cos(2 * math.pi * hr / 24),
            "other_buys_C": math.log1p(b["snipe_n"][0]),
            "other_buy_rel": min((b["snipe_sol"][0] / seed) if seed else 0.0, 10.0),
            "sells_C": math.log1p(b["sells_C"]),
            "move_C": max(-1.0, min(mv, 1.0)),
            "failed_C": math.log1p(b["failed_C"]),
            "creator_first_buy_rel": min((b.get("creator_first_buy_sol") or 0.0) / seed, 10.0) if seed else 0.0,
            "txs_before_creator_buy": math.log1p(b.get("txs_before_creator_buy") or 0),
        }
        by_creator.setdefault(b["creator"], []).append(r["pool"])


def trades(results, entry):
    """[(result, mid net, sized net, sol at entry)] for one entry row."""
    out = []
    for r in results:
        t = r["rows"].get(entry)
        if t is None:
            continue
        g, leg = t
        mid, sz = cb.net(g, leg), cb.net(g, leg, frac=cb.FRAC)
        if sz is None:
            continue
        out.append((r, mid, sz, leg[1] if leg else None))
    return out


def sol_profit(rows):
    """SOL made at 0.5% of pool SOL per trade (size = FRAC x SOL at entry; a rug loses the size)."""
    tot = 0.0
    for r, _mid, sz, sol0 in rows:
        base = sol0 if sol0 else (r["bundle"]["seed_sol"] or 0.0)
        tot += cb.FRAC * base * sz
    return tot


def _st(xs):
    if not xs:
        return "n     0"
    return (f"n {len(xs):5d}  mean {100 * statistics.fmean(xs):+7.2f}%  median {100 * statistics.median(xs):+7.2f}%"
            f"  win {100.0 * sum(1 for x in xs if x > 0) / len(xs):5.1f}%"
            f"  rugs {100.0 * sum(1 for x in xs if x <= -0.999) / len(xs):4.1f}%")


def oracle(results, entry, pools_day, sol_usd):
    tr = trades(results, entry)
    L = [f"-- {entry}: {len(tr)} pools priced"]
    for lab, k in (("mid (no size)", 1), ("0.5% of pool", 2)):
        win = [t for t in tr if t[k] > 0]
        sol = sol_profit(win)
        per_pool = sol / len(tr) if tr else 0.0
        L.append(f"  oracle {lab:14s} winners {len(win):5d} ({100.0 * len(win) / max(1, len(tr)):5.1f}%)  "
                 f"mean {100 * statistics.fmean([t[k] for t in win]) if win else 0:+7.2f}%  "
                 f"SOL made {sol:8.3f} (sized at 0.5%)  per pool seen {per_pool:.5f} SOL  "
                 f"-> x{pools_day:g}/day = {per_pool * pools_day:7.3f} SOL/day = ${per_pool * pools_day * sol_usd:,.0f}/day")
    L.append(f"  all pools (no filter) 0.5%: {_st([t[2] for t in tr])}  SOL {sol_profit(tr):+.3f}")
    return L


def _design(rows, names):
    return np.array([[r["f"][n] for n in names] for r, *_ in rows], dtype=float)


def fit(X, y):
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1.0
    Z = np.hstack([np.ones((len(X), 1)), (X - mu) / sd])
    beta, se, _ = fl._logit_fit(Z, y, ridge=1.0)
    return beta, se, mu, sd


def score(model, X):
    beta, _se, mu, sd = model
    return np.hstack([np.ones((len(X), 1)), (X - mu) / sd]) @ beta


def evaluate(results, entry, names, pools_day, sol_usd, export=None):
    tr = sorted(trades(results, entry), key=lambda t: t[0]["ts"])
    h = len(tr) // 2
    halves = (("fit early -> test late", tr[:h], tr[h:]), ("fit late -> test early", tr[h:], tr[:h]))
    L = [f"-- {entry}: features {', '.join(names)}"]
    passes = []
    for lab, train, test in halves:
        Xtr, Xte = _design(train, names), _design(test, names)
        ytr = np.array([1.0 if t[2] > 0 else 0.0 for t in train])
        if ytr.sum() < 3:
            L.append(f"  {lab}: only {int(ytr.sum())} winners in training, no fit")
            passes.append(False)
            continue
        m = fit(Xtr, ytr)
        s_tr, s_te = score(m, Xtr), score(m, Xte)
        L.append(f"  {lab}: train {len(train)} ({int(ytr.sum())} winners), test {len(test)} "
                 f"({sum(1 for t in test if t[2] > 0)} winners)")
        for c in CUTS:
            cut = float(np.percentile(s_tr, 100 - c))
            pick = [t for t, s in zip(test, s_te) if s >= cut]
            sol = sol_profit(pick)
            per_pool = sol / len(test) if test else 0.0
            L.append(f"    top {c:4.1f}% mid  {_st([t[1] for t in pick])}")
            L.append(f"    top {c:4.1f}% 0.5% {_st([t[2] for t in pick])}  SOL {sol:+.3f}  "
                     f"-> {per_pool * pools_day:+.3f} SOL/day = ${per_pool * pools_day * sol_usd:+,.0f}/day")
            if c == CUTS[0]:
                passes.append(bool(pick) and statistics.fmean([t[2] for t in pick]) > 0)
    Xall = _design(tr, names)
    yall = np.array([1.0 if t[2] > 0 else 0.0 for t in tr])
    if yall.sum() >= 3:
        beta, se, _mu, _sd = fit(Xall, yall)
        L.append("  coefficients (fit on all, z = beta/se): " +
                 ", ".join(f"{n} {b:+.2f} (z {b / s:+.1f})" for n, b, s in zip(names, beta[1:], se[1:])))
        if export:
            m_all = fit(Xall, yall)
            s_all = score(m_all, Xall)
            model = {"entry": entry, "features": list(names), "beta": [float(x) for x in m_all[0]],
                     "mu": [float(x) for x in m_all[2]], "sd": [float(x) for x in m_all[3]],
                     "cuts": {str(c): float(np.percentile(s_all, 100 - c)) for c in CUTS},
                     "n": len(tr), "winners": int(yall.sum()), "verdict_halves": passes,
                     "units": "seed SOL and seed tokens in UI units (decimals applied); hour from create_ts UTC"}
            with open(export, "w") as fh:
                json.dump(model, fh, indent=1)
            L.append(f"  model written to {export} (fit on all {len(tr)} pools; top-10% cut {model['cuts']['10.0']:+.4f})")
    L.append(f"  VERDICT {entry}: {'PASS' if passes and all(passes) else 'FAIL'} "
             f"(top-10% sized mean > 0 in both directions: {passes})")
    return L


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flows", nargs="+", required=True)
    ap.add_argument("--pulled", help="json {pool: pulled_ts or 0} (pulled_all.json)")
    ap.add_argument("--pools-day", type=float, default=958.0)
    ap.add_argument("--sol-usd", type=float, default=57.0)
    ap.add_argument("--export-model-cbuy", help="write the creator-first-buy (F_CBUY) model json")
    ap.add_argument("--export-model", help="write the creation-time (F_CREATE) N bundle model json for the live probe")
    ap.add_argument("--holds", default="2",
                    help="comma list of holds in slots (buy landing -> sell landing), e.g. 2,3,4; run in turn")
    a = ap.parse_args(argv)
    pulled = json.load(open(a.pulled)) if a.pulled else {}
    holds = [max(1, int(h)) for h in a.holds.split(",")]
    old, summary = cb.HOLD, []
    try:
        for h in holds:
            cb.HOLD = h
            if len(holds) > 1:
                print("\n" + "#" * 100 + f"\n# HOLD {h}\n" + "#" * 100, flush=True)
            L = run_hold(a, pulled, export=len(holds) == 1)
            summary.append((h, [x for x in L if x.startswith(("== Part", "-- ", "  oracle 0.5%", "  VERDICT"))
                                and not x.startswith("-- every")]))
    finally:
        cb.HOLD = old
    if len(holds) > 1:
        print("\n" + "=" * 100 + "\nSUMMARY BY HOLD (oracle at 0.5% of pool, filter verdicts; models not exported)")
        for h, lines in summary:
            print(f"\n hold {h}:")
            for x in lines:
                if x.startswith("== Part"):
                    print("  " + x.split(" (")[0].strip("= ").split(":")[0] + ":")
                elif not x.startswith("-- ") or "features" not in x:
                    print("    " + x.strip()[:160])
    return 0


def run_hold(a, pulled, export=True):
    results, skips, per_file = cb.run(a.flows, pulled)
    features(results, pulled)
    L = [f"Creation-slot buy filter: strict {cb.HOLD}-slot hold, {100 * cb.COST:g}% round trip, rugs -100%, "
         f"min SOL {cb.MIN_SOL:g}, sized at {100 * cb.FRAC:g}% of pool; {len(results)} pools with a creation tx; "
         f"per day at {a.pools_day:g} pools/day, SOL ${a.sol_usd:g}. Tips not priced.", "",
         "== Part 1: oracle ceiling (enter only the pools that won)"]
    for e in ENTRIES:
        L += oracle(results, e, a.pools_day, a.sol_usd)
    L += ["", "== Part 2: winner filter, time halves"]
    L += evaluate(results, "N bundle", F_N, a.pools_day, a.sol_usd)
    L += evaluate(results, "N+1", F_N1, a.pools_day, a.sol_usd)
    L += ["", "== Part 3: creation-time filter for the live probe (features known at the create_pool shred)"]
    L += evaluate(results, "N bundle", F_CREATE, a.pools_day, a.sol_usd, export=a.export_model if export else None)
    L += ["", "== Part 3b: creation-time filter + creator history (prior pools, prior LP pulls)"]
    L += evaluate(results, "N bundle", F_CREATE_PRIOR, a.pools_day, a.sol_usd)
    L += ["", "== Part 4: fire on the creator's first slot-C buy (entry right behind it; only pools where the creator "
          "buys in C)", "-- every such pool, no filter: mid " + _st([t[1] for t in trades(results, "N creator 1st buy")])
          + " | 0.5% " + _st([t[2] for t in trades(results, "N creator 1st buy")])]
    L += oracle(results, "N creator 1st buy", a.pools_day, a.sol_usd)
    L += evaluate(results, "N creator 1st buy", F_CBUY, a.pools_day, a.sol_usd, export=a.export_model_cbuy if export else None)
    print("\n".join(L), flush=True)
    return L


if __name__ == "__main__":
    sys.exit(main())
