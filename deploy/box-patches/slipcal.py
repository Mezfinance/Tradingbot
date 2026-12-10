"""slipcal.py (12-10, Jerome: calibrate the buy slippage so dip buys land reliably). Read only.

Part A (measure run, no money): for every dip fire that passes the trade filter (act10 >= ACT, pool age <= AGE s,
trade_ok), how far the price ROSE from the fire read (what the executor quotes min_out on) to the end of N, N+1
and N+2. A buy with tolerance T fills if the outside move before it lands is <= T (our own impact is already in
the quote). Prints the share of fires that would fill at each T, for landing in N+1 (worst of end-N, end-N+1) and
N+2 (worst up to end-N+2), and the smallest T that fills >= 90% / 95%. End-of-slot prices only (intra-slot
spikes unseen), so treat it as a floor on the tolerance.
Part B (armed run, probe.py nojito patch log): landed vs dropped, drops that failed on slippage, slippage the
landed buys actually used (1 - tokens received / quote) and the share that would have landed at each T, plus
the real wallet cost per trade.

    ~/sv/bin/python /root/ls/prev2/slipcal.py [--fires /root/ls/prev2/dip-fires.jsonl]
        [--trades /root/ls/prev2/nojito-trades.jsonl] [--act 6] [--age 240] [--cost 0.01] [--all]
"""
import argparse
import json
import os
import statistics

TOLS = [0.01, 0.02, 0.03, 0.05, 0.08, 0.10, 0.15, 0.20, 0.30]


def rows(path):
    if not os.path.exists(path):
        return []
    out = []
    for line in open(path):
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def q(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else None


def fill_table(lab, xs):
    if not xs:
        print("%s: no fires yet" % lab)
        return
    print("%s (n %d): rise median %+.2f%%  p90 %+.2f%%  p95 %+.2f%%  max %+.2f%%"
          % (lab, len(xs), 100 * statistics.median(xs), 100 * q(xs, 0.9), 100 * q(xs, 0.95), 100 * max(xs)))
    print("   tolerance " + " ".join("%6s" % ("%g%%" % (100 * t)) for t in TOLS))
    print("   fills     " + " ".join("%5.0f%%" % (100 * sum(x <= t for x in xs) / len(xs)) for t in TOLS))
    for goal in (0.9, 0.95):
        t = next((t for t in TOLS if sum(x <= t for x in xs) / len(xs) >= goal), None)
        print("   smallest tolerance filling >= %d%%: %s" % (100 * goal, ("%g%% (SLIP_BPS %d)" % (100 * t, round(1e4 * t))) if t else "> 30%"))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--fires", default="/root/ls/prev2/dip-fires.jsonl")
    ap.add_argument("--trades", default="/root/ls/prev2/nojito-trades.jsonl")
    ap.add_argument("--act", type=int, default=6)
    ap.add_argument("--age", type=float, default=240.0)
    ap.add_argument("--cost", type=float, default=0.01, help="cost the trigger takes off net_h (dip_trigger default 1%%)")
    ap.add_argument("--all", action="store_true", help="every fire, not only the ones that pass the trade filter")
    a = ap.parse_args(argv)

    fr = rows(a.fires)
    fires = [r for r in fr if r.get("kind") == "dip"]
    mids = {(r["pool"], r["slot"]): r for r in fr if r.get("kind") == "dip_mid"}
    rN, r1, r2 = [], [], []
    for f in fires:
        if not a.all:
            if (f.get("act10") or 0) < a.act or (f.get("watched_slots") or 0) < 10:
                continue
            if f.get("age_s") is not None and f["age_s"] > a.age:
                continue
            if not f.get("trade_ok", True):
                continue
        m = mids.get((f["pool"], f["slot"]))
        if not m or m.get("move_close") is None or m.get("net_h1") is None:
            continue
        if m["net_h1"] <= -0.999 or m.get("trap"):
            continue                                      # pulled: no fill question
        base = (1 + m["move_close"]) / (1 + f["move_fire"])   # end-of-N price / fire-read price
        e0 = base - 1
        e1 = base * (1 + m["net_h1"] + a.cost) - 1
        e2 = base * (1 + m["net_h2"] + a.cost) - 1 if (m.get("net_h2") is not None and m["net_h2"] > -0.999) else e1
        rN.append(e0)
        r1.append(max(e0, e1))
        r2.append(max(e0, e1, e2))
    print("PART A  measure: price rise from the fire read, %s" % ("all fires" if a.all else
          "fires passing the trade filter (act10 >= %d, age <= %gs, trade_ok)" % (a.act, a.age)))
    print("fires %d, usable (result in, not pulled) %d" % (len(fires), len(r1)))
    fill_table("lands in N   (end of N)", rN)
    fill_table("lands in N+1 (worst of end N, end N+1)", r1)
    fill_table("lands in N+2 (worst up to end N+2)", r2)

    tr = rows(a.trades)
    print()
    print("PART B  armed run (%s): %d rows" % (a.trades, len(tr)))
    if not tr:
        return
    landed = [t for t in tr if t.get("landed")]
    dropped = [t for t in tr if not t.get("landed")]
    sl = [t for t in dropped if t.get("slippage_err")]
    print("landed %d, dropped %d (%d on slippage, %d other), land rate %.0f%%, SLIP_BPS used %s"
          % (len(landed), len(dropped), len(sl), len(dropped) - len(sl), 100 * len(landed) / len(tr),
             sorted({t.get("slip_bps") for t in tr})))
    for t in dropped[-5:]:
        print("   drop %s  %s" % (t["pool"][:8], (t.get("why") or "")[:140]))
    used = [t["slip_used"] for t in landed if t.get("slip_used") is not None]
    if used:
        print("slippage used by landed buys: median %.2f%%  p90 %.2f%%  max %.2f%%"
              % (100 * statistics.median(used), 100 * q(used, 0.9), 100 * max(used)))
        n = len(used) + len(sl)
        print("   tolerance " + " ".join("%6s" % ("%g%%" % (100 * t)) for t in TOLS))
        print("   would land" + " ".join("%5.0f%%" % (100 * sum(x <= t for x in used) / n) for t in TOLS)
              + "   (slippage drops counted as misses at every tolerance <= SLIP_BPS)")
    if landed:
        sol = [t["bal_delta_lam"] / 1e9 for t in landed if t.get("bal_delta_lam") is not None]
        cost = [t["cost"] * t["lam"] / 1e9 for t in landed if t.get("cost") is not None and t.get("lam")]
        print("wallet per trade: mean %+.5f SOL  median %+.5f  sum %+.4f SOL" % (statistics.fmean(sol), statistics.median(sol), sum(sol)))
        if cost:
            print("cost beyond mid move per trade (fees + tip + priority + impact + rent left): mean %.5f SOL  median %.5f"
                  % (statistics.fmean(cost), statistics.median(cost)))
        hs = [t["hold_slots"] for t in landed if t.get("hold_slots") is not None]
        if hs:
            print("hold slots (buy land -> sell land): median %s  min %s  max %s" % (statistics.median(hs), min(hs), max(hs)))
        sb = [t["sig_to_buy"] for t in landed if t.get("sig_to_buy") is not None]
        if sb:
            print("signal -> buy lands: " + ", ".join("N+%d x%d" % (k, sb.count(k)) for k in sorted(set(sb))))


if __name__ == "__main__":
    main()
