"""potsum.py (12-05): one report for every strategy in the pot (Jerome: "throw all of the profitable strategies into
one pot"), measure-only results from the prev2 runner's logs. Per strategy, then the POT with one position per pool
across strategies (earliest fire wins the pool until its exit slot).

    ~/sv/bin/python /root/ls/prev2/potsum.py                      # defaults below
    ~/sv/bin/python /root/ls/prev2/potsum.py --mom-hold 30 --sol-usd 57

Strategies read:
  dip  dip-fires.jsonl  kind dip / dip_mid   (20-50% down at N, hold 3; mid_net already net of the 1% cost)
  mom  mom-fires.jsonl  kind mom / mom_mid   (age <= 30 s, +5..+20% over 10 slots; holds 20/30/40, --mom-hold picks
                                              the one the pot uses; every hold is printed)
Sized returns: buy `frac` x pool SOL at entry, constant-product impact on both legs (same formula as the studies),
minus the 1% round trip; a trap stays -100%. Days = slot span x 0.4 s, counted from the first mom fire when the pot
is compared (the dip log goes back further). $/day = sum(net x size) / days x SOL price; tiny samples are noise.
"""
import argparse
import json
import statistics

COST = 0.01


def load(path, kinds):
    out = {k: [] for k in kinds}
    try:
        fh = open(path)
    except OSError:
        return out
    for line in fh:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") in out:
            out[r["kind"]].append(r)
    return out


def sized(net, se, sx, frac):
    if net <= -0.999:
        return -1.0
    g = net + COST + 1.0
    if not frac:
        return g - 1.0 - COST
    return max(-1.0, g / ((1 + frac) * (1 + frac * se * g / max(sx, 1))) - 1.0 - COST)


def stat(xs):
    if not xs:
        return "n    0"
    return "n %4d  mean %+6.2f%%  median %+6.2f%%  win %3.0f%%  traps %d" % (
        len(xs), 100 * statistics.fmean(xs), 100 * statistics.median(xs), 100 * sum(x > 0 for x in xs) / len(xs),
        sum(x <= -0.999 for x in xs))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dip", default="/root/ls/prev2/dip-fires.jsonl")
    ap.add_argument("--mom", default="/root/ls/prev2/mom-fires.jsonl")
    ap.add_argument("--mom-hold", default="40")
    ap.add_argument("--fracs", default="0.003,0.005")
    ap.add_argument("--sol-usd", type=float, default=57.0)
    a = ap.parse_args()
    fracs = [float(x) for x in a.fracs.split(",")]

    d = load(a.dip, ("dip", "dip_mid"))
    m = load(a.mom, ("mom", "mom_mid"))
    trades = []   # (strategy, pool, slot, exit_slot, net_mid, se, sx)
    dmid = {(r["pool"], r["slot"]): r for r in d["dip_mid"]}
    for f in d["dip"]:
        r = dmid.get((f["pool"], f["slot"]))
        if r is not None:
            trades.append(("dip", f["pool"], f["slot"], f["exit_slot"], r["mid_net"], f["sol"], f["sol"]))
    mom_by_hold = {}
    for r in m["mom_mid"]:
        for h, net in r["mid_net"].items():
            mom_by_hold.setdefault(h, []).append(r)
        r_net = r["mid_net"].get(a.mom_hold)
        if r_net is not None:
            trades.append(("mom", r["pool"], r["slot"], r["slot"] + 1 + int(a.mom_hold), r_net,
                           r.get("sol_entry") or r["sol"], (r.get("sol_exit") or {}).get(a.mom_hold) or r["sol"]))
    print("fires: dip %d (results %d), mom %d (results %d)" % (len(d["dip"]), len(d["dip_mid"]), len(m["mom"]),
                                                               len(m["mom_mid"])))
    if not trades:
        print("no results yet")
        return
    start = min((f["slot"] for f in m["mom"]), default=min(t[2] for t in trades))
    end = max(t[2] for t in trades)
    days = max((end - start) * 0.4 / 86400, 1e-9)
    print("pot window: slots %d..%d = %.2f days (from the first mom fire)" % (start, end, days))

    def block(label, rows):
        print("\n%s" % label)
        print("  mid-to-mid      " + stat([t[4] for t in rows]))
        for fr in fracs:
            xs = [sized(t[4], t[5], t[6], fr) for t in rows]
            pnl = sum(x * fr * t[5] / 1e9 for x, t in zip(xs, rows))
            print("  %.1f%% of pool  %s  size %.3f SOL/trade  P&L %+.3f SOL = %+.2f SOL/day = $%+.0f/day" % (
                100 * fr, stat(xs), sum(fr * t[5] for t in rows) / len(rows) / 1e9, pnl, pnl / days,
                pnl / days * a.sol_usd))

    win = [t for t in trades if t[2] >= start]
    for s in ("dip", "mom"):
        block("%s (in the pot window, %.1f fires/day)" % (s, sum(t[0] == s for t in win) / days),
              [t for t in win if t[0] == s])
    allip = [t for t in trades if t[0] == "dip"]
    if len(allip) > len([t for t in win if t[0] == "dip"]):
        print("\n(dip over its whole log: %s)" % stat([t[4] for t in allip]))
    if mom_by_hold:
        print("\nmom by hold (mid-to-mid, every result):")
        for h in sorted(mom_by_hold, key=int):
            print("  hold %3s  %s" % (h, stat([r["mid_net"][h] for r in mom_by_hold[h]])))
    busy, pot = {}, []
    for t in sorted(win, key=lambda t: t[2]):
        if t[2] <= busy.get(t[1], -1):
            continue
        busy[t[1]] = t[3]
        pot.append(t)
    block("POT: one position per pool across strategies (%d of %d fires taken; dip %d, mom %d)" % (
        len(pot), len(win), sum(t[0] == "dip" for t in pot), sum(t[0] == "mom" for t in pot)), pot)


if __name__ == "__main__":
    main()
