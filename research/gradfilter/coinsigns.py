#!/usr/bin/env python3
"""coinsigns.py (12-26, Jerome on 4Ftq7jck: skipped live at rts 0.361, would have passed rts 0.5 / top10 0.40 and
dumped; 'is there a filter that would have screened this one out while keeping the winners?', 'don't do a full check').

FREE, no RPC. Runs on the box in /root/ls/gradfilter (truehold.py + gradfilter.new beside it, study data in d/).

  1. THE COIN: every sniper row for it (grad-ride.jsonl) and its curve history from the sniper's own grad-rts
     checkpoint (net curve tokens and buy/sell bits per wallet): holders, wallets, trades, round trips, transfer
     sellers (sold more than they bought on the curve), near-equal bag groups, 0.2-1% holders. The checkpoint can hold
     a few trades after the skip (it is tailed until completion).
  2. THE STUDY SET (d/pools.jsonl, 12-09 .. 12-19) at caps 1 and 4 with the live exit: hold 900 s, SL 25 from +2 s,
     trail 25 armed once the bag is +40% (fills at the next read), top1 <= 0.20; gates rts 0.35 / 0.50 x top10
     0.30 / 0.40 and the coins the loosening adds on their own. Both halves, with and without the best coin.
  3. EACH SIGN of the coin as a skip rule on the loosened set (cut at the coin's own value): winners and losers
     removed, SOL removed, both halves. A sign that removes more winners' SOL than losers' doesn't help.

  python3 coinsigns.py 4Ftq7jck [--ride /root/ls/prev2/grad-ride.jsonl] [--rts-dir /root/ls/prev2/grad-rts]
Post-migration flow of the coin (who dumped) is NOT read here: the sniper keeps no pool data for skipped coins.
"""
import argparse
import glob
import json
import os
import statistics as stx
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import truehold as th  # noqa: E402  (loads gradfilter.new / gradfilter.py beside it)

gf = th.gf
SUPPLY = gf.SUPPLY
SIGNS = ("holders", "uniq_wallets", "n_trades", "trades_per_wallet", "xfer_n", "xfer_sold_share", "neg_top_n",
         "cl_size_n", "cl_mid_n")


def read_jsonl(path):
    out = []
    if not os.path.exists(path):
        return out
    with open(path) as fh:
        for ln in fh:
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
    return out


def ckpt_signs(d):
    """Same definitions as gradfilter.features / cluster_feats, from net curve tokens per wallet."""
    pos, w = d.get("pos") or {}, d.get("w") or {}
    held = sorted((v for v in pos.values() if v > 1.0), reverse=True)
    tops = held[:60]
    vs = sorted(tops)
    best, j = 0, 0
    for i in range(len(vs)):
        while vs[i] > vs[j] * 1.03:
            j += 1
        best = max(best, i - j + 1)
    neg = [-v for v in pos.values() if v < -1.0]
    n_w = len(w) or len(pos)
    s = {"holders": len(held), "uniq_wallets": n_w, "n_trades": d.get("trades"),
         "trades_per_wallet": (d.get("trades") or 0) / max(n_w, 1),
         "rts": sum(1 for b in w.values() if b == 3) / max(n_w, 1) if w else None,
         "top1": held[0] / SUPPLY if held else 0.0, "top10": sum(held[:10]) / SUPPLY,
         "xfer_n": len(neg), "xfer_sold_share": sum(neg) / SUPPLY, "neg_top_n": sum(1 for v in neg if v >= 0.002 * SUPPLY),
         "cl_size_n": best, "cl_mid_n": sum(1 for v in tops if 0.002 * SUPPLY <= v <= 0.01 * SUPPLY)}
    return s


def walk(path, S, hold=900, sl=25.0, delay=2.0, trail=25.0, arm=40.0):
    peak, last = None, None
    for i, (t, v) in enumerate(path):
        if t > hold:
            break
        last = i
        if sl and t >= delay and v <= S * (1 - sl / 100.0):
            return i, "sl"
        if trail and peak is not None and peak >= S * (1 + arm / 100.0) and v <= peak * (1 - trail / 100.0):
            return i, "trail"
        peak = v if peak is None else max(peak, v)
    return last, "hold"


def study_set(raw, cap, a):
    out = []
    for p in raw:
        if not (p.get("marks") or {}).get("900"):
            continue
        w = gf.window_rows(p, cap, th.ns(a, hold=900, sl=25.0))
        if w is None or w[1][1]["big_c"] >= 5.0:
            continue
        f = dict(w[0])
        f.update(gf.cluster_feats(p, cap))
        if f.get("n_trades") and f.get("uniq_wallets"):
            f["trades_per_wallet"] = f["n_trades"] / f["uniq_wallets"]
        S = w[1][0]
        path = gf.ride_path(p, S, 125.0)
        if not path:
            continue
        i, kind = walk(path, S)
        if i is None:
            continue
        v = path[i][1] if kind == "hold" or i + 1 >= len(path) else path[i + 1][1]
        out.append({"f": f, "S": S, "net": v - S - a.fixed, "bt": p["mig_bt"], "mint": p["mint"]})
    return out


def gate(r, rts, top10, top1=0.20):
    f = r["f"]
    return (f.get("round_trip_share") is not None and f["round_trip_share"] <= rts and f.get("top10") is not None
            and f["top10"] < top10 and (f.get("top1") or 0) <= top1)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("coin", help="mint or curve prefix")
    ap.add_argument("--ride", default="/root/ls/prev2/grad-ride.jsonl")
    ap.add_argument("--rts-dir", default="/root/ls/prev2/grad-rts")
    ap.add_argument("--src", default="d")
    ap.add_argument("--caps", default="1,4")
    ap.add_argument("--fixed", type=float, default=0.004)
    a = ap.parse_args(argv)

    # 1. the coin
    rows = [r for r in read_jsonl(a.ride) if str(r.get("mint") or "").startswith(a.coin)
            or str(r.get("curve") or "").startswith(a.coin)]
    mint = next((r["mint"] for r in rows if r.get("mint")), None)
    curve = next((r["curve"] for r in rows if r.get("curve")), None)
    print("COIN %s: mint %s curve %s, %d sniper rows" % (a.coin, mint, curve, len(rows)))
    for r in rows[-8:]:
        print("  %s kind %s rem %s rts %s top10 %s top1 %s src %s | %s" % (
            r.get("t") or r.get("ts"), r.get("kind"), r.get("rem_sol"), r.get("rts"), r.get("top10"), r.get("top1"),
            r.get("top_src") or r.get("rts_state"), str(r.get("skip") or r.get("reason") or r.get("exit") or "")[:90]))
    ck = None
    if curve and os.path.exists(os.path.join(a.rts_dir, curve + ".json")):
        ck = os.path.join(a.rts_dir, curve + ".json")
    else:
        for path in glob.glob(os.path.join(a.rts_dir, "*.json")):
            name = os.path.basename(path)
            if name.startswith(a.coin):
                ck = path
                break
            if mint is None:
                continue
            with open(path) as fh:
                head = fh.read(400)
            if mint in head:
                ck = path
                break
    coin = None
    if ck:
        with open(ck) as fh:
            d = json.load(fh)
        coin = ckpt_signs(d)
        print("  curve history (grad-rts checkpoint, state %s, %s trades): %s" % (
            d.get("state"), d.get("trades"), "  ".join("%s %s" % (k, round(v, 4) if isinstance(v, float) else v)
                                                       for k, v in coin.items())))
    else:
        print("  no grad-rts checkpoint found for it: signs below use only the sniper row values")
        last = next((r for r in reversed(rows) if r.get("rts") is not None), {})
        coin = {"rts": last.get("rts"), "top10": last.get("top10"), "top1": last.get("top1")}

    # 2. the study set under the live exit
    raw = [p for p in gf.latest_rows(gf.read_jsonl(os.path.join(a.src, "pools.jsonl"))).values()
           if p.get("trades") and p.get("reached_start")]
    raw.sort(key=lambda p: p["mig_bt"])
    print("\nSTUDY SET %s, live exit: hold 900 s, SL 25 from +2 s, trail 25 armed at +40%%, next-read fill, top1 <= "
          "0.20, no >= 5 SOL migration-slot buy, reachable end-of-slot entry. Old curve-only top counts." % a.src)
    for cap in [float(x) for x in a.caps.split(",")]:
        st = study_set(raw, cap, a)
        if not st:
            print("  cap %.1f: no rows" % cap)
            continue
        mid = stx.median([r["bt"] for r in st])
        L = lambda rr: [(r["S"], r["net"], r["bt"]) for r in rr]
        print("\n  cap %.1f (%d reachable rides)" % (cap, len(st)))
        for rts, t10 in ((0.35, 0.30), (0.35, 0.40), (0.50, 0.30), (0.50, 0.40)):
            print("    rts <= %.2f top10 < %.2f  %s" % (rts, t10, th.line(L([r for r in st if gate(r, rts, t10)]), mid)))
        added = [r for r in st if gate(r, 0.50, 0.40) and not gate(r, 0.35, 0.30)]
        print("    ADDED by loosening alone  %s" % th.line(L(added), mid))
        band = [r for r in added if r["f"]["round_trip_share"] > 0.35]
        print("      of which rts 0.35-0.50  %s" % th.line(L(band), mid))
        print("      of which top10 0.30-0.40 (rts <= 0.35)  %s" % th.line(
            L([r for r in added if r["f"]["round_trip_share"] <= 0.35]), mid))
        # 3. coin signs as skip rules on the loosened set
        loose = [r for r in st if gate(r, 0.50, 0.40)]
        print("    COIN SIGNS as skip rules on rts <= 0.50 / top10 < 0.40 (n %d, SOL %+.2f); cut at the coin's value, "
              "direction = the coin's side of the median:" % (len(loose), sum(r["net"] for r in loose)))
        tested = 0
        for k in SIGNS:
            cv = (coin or {}).get(k)
            vals = [r["f"].get(k) for r in loose if r["f"].get(k) is not None]
            if cv is None or len(vals) < 10:
                continue
            tested += 1
            med = stx.median(vals)
            hi = cv >= med
            hit = [r for r in loose if r["f"].get(k) is not None and ((r["f"][k] >= cv) if hi else (r["f"][k] <= cv))]
            pct = 100.0 * sum(1 for v in vals if v <= cv) / len(vals)
            w = [r for r in hit if r["net"] > 0]
            lz = [r for r in hit if r["net"] <= 0]
            h = lambda rr, first: sum(r["net"] for r in rr if (r["bt"] < mid) == first)
            print("      skip %-18s %s %-8s (coin at p%3.0f): removes %3d (win %2d %+6.2f SOL, lose %2d %+6.2f SOL) "
                  "net removed %+6.2f | h1 %+5.2f h2 %+5.2f" % (
                      k, ">=" if hi else "<=", round(cv, 4) if isinstance(cv, float) else cv, pct, len(hit), len(w),
                      sum(r["net"] for r in w), len(lz), sum(r["net"] for r in lz), sum(r["net"] for r in hit),
                      h(hit, True), h(hit, False)))
        print("      (%d signs tested on one coin: one of them looking good by chance is expected; a sign helps only if "
              "'net removed' is negative in BOTH halves)" % tested)


if __name__ == "__main__":
    main()
