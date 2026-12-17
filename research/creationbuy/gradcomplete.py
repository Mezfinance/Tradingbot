"""Graduation snipe: buy the CURVE-COMPLETING step instead of buying the pool after the migration (Jerome 12-17).

FREE: reads files the 12-16 study already saved on the hx helper, no RPC.
  --base   grbase.jsonl   (gradcheck --baseline: pool reserves right after the migration tx = e0, after the first
                           buy = e1, and at +5 / +20 / +60 min = x5 / x20 / x60; vault balances)
  --timing grtiming.jsonl (gradcheck --timing --jito: completing tx, cranker, first buyer class, Jito bundle ids)
  --skip   flows-grad2.jsonl.skip (fetch_grad --migrations-only: every pumpswap pool of a 'pump' mint that was NOT
                           a 50-100 SOL migration, with its seed SOL) + --kept N (pools written to flows-grad2.jsonl)

Entry (completion buy): we buy the LAST S SOL of a standard pump curve. Curve constants (pump Global defaults):
virtual token 1,073,000,000, virtual SOL 30, real tokens 793,100,000, so the curve completes at virtual token
279,900,000 and virtual SOL 30 x 1073 / 279.9 = 115.0 (real SOL 85.0). Our tokens = constant product on those
virtual reserves for S / (1 + curve fee) SOL. Mayhem / non-standard coins are left out by the seed-token filter
(pool seed 1.9-2.2e8 tokens). Exit = whole bag sold into the pool's VAULT reserves at +5 / +20 / +60 min (as the
12-16 baseline), 1% sell fee, minus --fixed-sol (fees) and --tip-sol (Jito tip to land the bundle, a guess: we
have no price for winning the completion). Vault reserves are conservative: the pool prices as if its quote side
held ~85 SOL vs ~67 in the vault (boost virtual quote, unverified), so a sale may get more than shown.

The counterfactual we can't see: when WE complete, the completer's own bundle (complete + migrate + big buy)
fails, so a big first buy that rode in the migration's own Jito bundle probably does not come. Rows are split by
how the first buy arrived; for 'same bundle' pools the +5 min exit is optimistic and the 'opening' exit (sold
into the reserves right after the migration, nothing after it) is the floor.

    python gradcomplete.py --base grbase.jsonl --timing grtiming.jsonl [--skip flows-grad2.jsonl.skip --kept N]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics

VT0, VQ0, RT0 = 1_073_000_000.0, 30.0, 793_100_000.0
VT_END = VT0 - RT0                      # 279,900,000 tokens
K = VT0 * VQ0
VQ_END = K / VT_END                     # ~115.0 SOL
SELL_FEE = 0.01


def curve_tokens(S, fee_bps=125.0):
    """Tokens for the last S SOL (fee included in S) of a standard curve."""
    net = S / (1 + fee_bps / 1e4)
    vq_before = VQ_END - net
    if vq_before <= VQ0:
        return None
    return K / vq_before - VT_END


REAL_END = VQ_END - VQ0               # ~85.0 real SOL at completion


def sell(tok, res, boost=0.0):
    """Proceeds of selling tok into (X vault SOL, Y tokens); boost = virtual SOL added to X for pricing (capped at X)."""
    X, Y = res
    if not X or not Y or X <= 0 or Y <= 0:
        return None
    return min(X, (1 - SELL_FEE) * (X + boost) * tok / (Y + tok))


def pool_buy_tokens(S, res, boost=0.0):
    X, Y = res
    return (1 - SELL_FEE) * Y * S / (X + boost + S)


def load(path):
    out = {}
    if path and os.path.exists(path):
        for line in open(path):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("pool"):
                out[r["pool"]] = r
    return out


def _err(v):
    return v is None or str(v).startswith("err")


def bundle_kind(t):
    if not t:
        return "no timing row"
    if not t.get("big_sig"):
        return "no first buy"
    mb, bb = t.get("mig_bundle"), t.get("big_bundle")
    if _err(mb) or (bb is not None and str(bb).startswith("err")):
        return "bundle lookup error"
    if bb and bb == mb:
        return "big buy SAME bundle as migration"
    return "big buy own bundle / none"


def line(name, rs, S):
    if len(rs) < 3:
        return f"    {name:34s} n {len(rs):3d}"
    h = len(rs) // 2
    srt = sorted(rs)
    return (f"    {name:34s} n {len(rs):3d}  mean {100 * statistics.mean(rs):+7.1f}%  median "
            f"{100 * statistics.median(rs):+7.1f}%  win {100 * sum(x > 0 for x in rs) / len(rs):3.0f}%  "
            f"SOL/trade {S * statistics.mean(rs):+6.2f}  ex-top3 {100 * statistics.mean(srt[:-3]) if len(rs) > 5 else 0:+6.1f}%"
            f"  halves {100 * statistics.mean(rs[:h]):+6.1f} / {100 * statistics.mean(rs[h:]):+6.1f}")


def report(base, timing, sizes=(1.0, 2.5, 5.0), fee_bps=125.0, fixed=0.01, tip=0.01, tok_lo=1.9e8, tok_hi=2.2e8,
           boost_mode=False):
    rows = [b for b in base.values() if b.get("e0") and b["e0"][0] > 1 and tok_lo <= (b["e0"][1] or 0) <= tok_hi]
    rows.sort(key=lambda b: b.get("t0") or 0)            # time order for halves
    title = ("VAULT + BOOST (pool quote priced as vault + (85.0 - opening vault SOL), "
             "UNVERIFIED: matches the 0.88-0.94 cp ratio seen on real buys)" if boost_mode
             else "VAULT reserves only (conservative, as the 12-16 baseline)")
    print("\n\n######## PRICING: " + title)
    print(f"=== COMPLETION BUY vs BUY AFTER THE MIGRATION ({len(rows)} real migrations with baseline reserves,"
          f" of {len(base)} baseline rows)")
    print(f"  curve end: virtual {VQ_END:.2f} SOL / {VT_END / 1e6:.1f}M tokens, last price {VQ_END / VT_END:.3e} SOL/token;"
          f" curve fee {fee_bps:.0f} bps, sell fee 1%, fixed {fixed} SOL + tip {tip} SOL per trade (tip = guess)")
    if rows:
        op = [b["e0"][0] / b["e0"][1] for b in rows]
        print(f"  pool opening price on vault reserves: median {statistics.median(op):.3e} "
              f"({100 * (statistics.median(op) / (VQ_END / VT_END) - 1):+.1f}% vs the curve's last price);"
              f" opening vault SOL median {statistics.median(b['e0'][0] for b in rows):.1f}")
    for S in sizes:
        tc = curve_tokens(S, fee_bps)
        print(f"\n  --- {S:g} SOL: completion buy gets {tc / 1e6:.2f}M tokens (avg {S / tc:.3e} SOL/token)")
        for m in (5, 20, 60):
            groups = {}
            for b in rows:
                x = b.get(f"x{m}")
                if not x:
                    continue
                V = max(0.0, REAL_END - b["e0"][0]) if boost_mode else 0.0
                v = sell(tc, x, V)
                if v is None:
                    continue
                r_c = (v - fixed - tip) / S - 1
                v0 = sell(pool_buy_tokens(S, b["e0"], V), x, V)
                r_e0 = (v0 - fixed) / S - 1 if v0 is not None else None
                vo = sell(tc, b["e0"], V)
                r_open = (vo - fixed - tip) / S - 1 if vo is not None else None
                k = bundle_kind(timing.get(b["pool"]))
                for g in ("all", k):
                    d = groups.setdefault(g, {"c": [], "e0": [], "open": []})
                    d["c"].append(r_c)
                    if r_e0 is not None:
                        d["e0"].append(r_e0)
                    if r_open is not None and m == 5:
                        d["open"].append(r_open)
            print(f"  exit +{m} min:")
            for g in ["all"] + sorted(k for k in groups if k != "all"):
                d = groups[g]
                print(f"   [{g}]")
                print(line("completion buy (ours)", d["c"], S))
                print(line("E0 = pool buy right after migration", d["e0"], S))
                if m == 5:
                    print(line("completion, sold at OPENING reserves", d["open"], S))
    # dumps: pool SOL / price at +min vs opening
    print("\n=== DUMPS after real migrations (vault reserves vs opening)")
    for m in (5, 20, 60):
        xs = [(b["e0"], b[f"x{m}"]) for b in rows if b.get(f"x{m}")]
        if not xs:
            continue
        pr = [(x[0] / x[1]) / (e[0] / e[1]) - 1 for e, x in xs if x[1] and x[0]]
        dead = sum(x[0] < 0.05 * e[0] for e, x in xs)
        print(f"  +{m:2d} min n {len(xs):3d}: price vs opening median {100 * statistics.median(pr):+6.1f}%  "
              f"<= -50% {sum(p <= -0.5 for p in pr)}  <= -90% {sum(p <= -0.9 for p in pr)}  "
              f"pool SOL < 5% of opening {dead}")


def skip_report(path, kept):
    seeds, why = [], {}
    for line_ in open(path):
        p = line_.split()
        if len(p) < 2:
            continue
        w = p[1]
        if w.startswith("seed-sol-"):
            try:
                seeds.append(float(w[len("seed-sol-"):]))
            except ValueError:
                pass
            why["seed SOL outside 50-100"] = why.get("seed SOL outside 50-100", 0) + 1
        elif w.startswith("seed-tok-"):
            why["seed tokens outside 1.9-2.2e8 (mayhem / other)"] = why.get(
                "seed tokens outside 1.9-2.2e8 (mayhem / other)", 0) + 1
        else:
            why[w] = why.get(w, 0) + 1
    tot = sum(why.values()) + kept
    print(f"\n=== WHAT A 'GRADUATED' pump MINT POOL IS ({tot} pumpswap pools of 'pump' mints checked)")
    print(f"  real migrations (seed 50-100 SOL, 1.9-2.2e8 tokens): {kept} ({100 * kept / max(1, tot):.0f}%)")
    for w, n in sorted(why.items(), key=lambda x: -x[1]):
        print(f"  {w:48s} {n:6d} ({100 * n / max(1, tot):.0f}%)")
    if seeds:
        b = [(0, 0.1), (0.1, 1), (1, 10), (10, 50), (50, 100), (100, 1e18)]
        print("  seed SOL of the skipped seed-SOL pools: " + ", ".join(
            f"{lo:g}-{hi:g}: {sum(lo <= s < hi for s in seeds)}" if hi < 1e17 else f">= {lo:g}: {sum(s >= lo for s in seeds)}"
            for lo, hi in b))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base", default="grbase.jsonl")
    ap.add_argument("--timing", default="grtiming.jsonl")
    ap.add_argument("--skip", default="")
    ap.add_argument("--kept", type=int, default=0, help="pools written to flows-grad2.jsonl (wc -l)")
    ap.add_argument("--sizes", default="1,2.5,5")
    ap.add_argument("--curve-fee-bps", type=float, default=125.0)
    ap.add_argument("--fixed-sol", type=float, default=0.01)
    ap.add_argument("--tip-sol", type=float, default=0.01)
    a = ap.parse_args(argv)
    base, timing = load(a.base), load(a.timing)
    for bm in (False, True):
        report(base, timing, [float(x) for x in a.sizes.split(",")], a.curve_fee_bps, a.fixed_sol, a.tip_sol,
               boost_mode=bm)
    if a.skip:
        skip_report(a.skip, a.kept)


if __name__ == "__main__":
    main()
