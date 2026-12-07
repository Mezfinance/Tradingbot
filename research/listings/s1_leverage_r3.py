"""R3 leverage profiles computed exactly like the main book's dashboard backtest columns (12-07, Jerome: 'make sure it
has 1Y median, not backtest results ... the same thing with R3 and the old book').

The main book's columns (shortbook/leverage.py BACKTEST) come from s1_leverage.py on the 11-02 core trades: $1M, sized
on the starting capital, 10% of NAV x L per short, 2% of OI cap, isolated margin (liquidated at 1/L - 2.5%), 0.10 sqrt
impact, 7-day funding, HALF edge (every path drifts up by half the set's mean edge over 7 days); Sharpe and max DD from
the replay, 1y median / P(DD>30%) / P(NAV < half) from 300 one-year Monte Carlo runs (Poisson arrivals, trades
resampled). This script runs the same functions (imported from s1_leverage.py, unchanged) on the 12-06 expansion trades
(cex/s1_trades_all.json) for two sets built by s1_sizing.sets: 'live four (now)' (the old book's groups, recomputed on
the new data, as a like-for-like check) and R3. Missing OI / 24 h volume / funding get the set's 25th-percentile OI and
volume and median funding, as s1_trades.py does.

Read-only on s1x: cd /tmp/s1x && python -u scripts/s1_leverage_r3.py  (~5-10 min). The last block prints the lines to
paste into shortbook/leverage.py."""
import json, os, sys, time
import numpy as np
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import s1_leverage as LV  # noqa: E402
import s1_sizing as SZ  # noqa: E402

LEVERS = [1, 1.5, 2, 3, 4]
NAV0 = 1e6
SETS = ("live four (now)", "R3 (R2 + A tier-1)")


def prepare(trades):
    T = [dict(t) for t in sorted(trades, key=lambda t: t["ts"])]
    ois = [t["oi"] for t in T if t.get("oi")]
    vols = [t["vol24"] for t in T if t.get("vol24")]
    fs = [t["funding"] for t in T if t.get("funding") is not None]
    o25 = float(np.percentile(ois, 25)) if ois else 2e6
    v25 = float(np.percentile(vols, 25)) if vols else 3e7
    fmed = float(np.median(fs)) if fs else 0.0
    est = 0
    for t in T:
        est += not t.get("oi")
        t["oi"] = t.get("oi") or o25
        t["vol24"] = t.get("vol24") or v25
        t["funding"] = fmed if t.get("funding") is None else t["funding"]
        t["dense"] = LV.dense(t["path"])
    edge = float(np.mean([t["short"] for t in T]))
    return T, edge, est


def main(path="cex/s1_trades_all.json", sims=None):
    if sims:
        LV.SIMS = sims
    S = SZ.sets(json.load(open(path)))
    out = {}
    rng = np.random.default_rng(1)
    for name in SETS:
        T, edge, est = prepare(S[name])
        yrs = (T[-1]["ts"] - T[0]["ts"]) / (365 * 86400)
        print(f"\n=== {name}: {len(T)} trades {time.strftime('%Y-%m-%d', time.gmtime(T[0]['ts']))}.."
              f"{time.strftime('%Y-%m-%d', time.gmtime(T[-1]['ts']))} ({len(T) / yrs:.0f}/yr), mean 7-day short "
              f"{edge * 100:+.1f}%, OI estimated for {est} ===", flush=True)
        for case, shift in (("full", 0.0), ("half", 0.5 * edge)):
            print(f"-- ${NAV0:,.0f}, isolated margin, {case} edge --")
            print(f"{'L':>4} {'CAGR':>7} {'maxDD':>7} {'Sharpe':>6} {'liq':>4} {'capped':>6}   MC 1y: p10/p50/p90  DD p90  P(loss) P(half) P(DD>30%)")
            for L in LEVERS:
                c, s = LV.run(T, NAV0, L, "isolated", shift)
                m = LV.metrics(c, NAV0)
                q = LV.mc(T, NAV0, L, "isolated", shift, rng)
                f = lambda x: "-" if x is None else f"{x:.2f}"
                print(f"{L:>4} {m['cagr'] * 100:>6.0f}% {m['max_dd'] * 100:>6.0f}% {f(m['sharpe']):>6} {s['liquidated']:>4} {s['capped']:>6}"
                      f"   {q['ret_p10'] * 100:+.0f}/{q['ret_p50'] * 100:+.0f}/{q['ret_p90'] * 100:+.0f}%  {q['dd_p90'] * 100:.0f}%"
                      f"  {q['p_loss'] * 100:5.0f}%  {q['p_ruin'] * 100:5.0f}%  {q['p_dd30'] * 100:6.0f}%", flush=True)
                if case == "half":
                    out.setdefault(name, {})[f"{L:g}"] = [round(m["sharpe"] or 0, 2), round(m["max_dd"] * 100),
                                                         round(q["ret_p50"] * 100), round(q["p_dd30"] * 100), round(q["p_ruin"] * 100)]
    print("\nshortbook/leverage.py lines (half edge, $1M: Sharpe / max DD / 1y median / P(DD>30%) / P(NAV < half)):")
    for name, v in out.items():
        print(f"  {name}: {json.dumps(v)}")
    print("done")
    return out


if __name__ == "__main__":
    main(*(sys.argv[1:2] or []))
