"""clocksum.py (12-04): summary of the clock-buys MEASURE log, split by predicted leg band so the live cutoff
(2/3/4/5%) can be picked. Stdlib. Usage: ~/sv/bin/python clocksum.py [/root/ls/prev2/clock-fires.jsonl]"""
import json
import statistics
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "/root/ls/prev2/clock-fires.jsonl"
fires, mids = [], {}
for line in open(path):
    try:
        r = json.loads(line)
    except ValueError:
        continue
    if r.get("kind") == "clock":
        fires.append(r)
    elif r.get("kind") == "clock_mid":
        mids[(r["pool"], r["slot"])] = r
rows = [(f, mids.get((f["pool"], f["slot"]))) for f in fires]
done = [(f, m) for f, m in rows if m]
print("clock fires %d, with a result %d, pools %d" % (len(fires), len(done), len({f["pool"] for f in fires})))
if fires:
    s0, s1 = fires[0]["slot"], fires[-1]["slot"]
    hours = max((s1 - s0) * 0.4 / 3600.0, 1e-9)
    print("slots %d -> %d (~%.1f h at 0.4 s/slot): %.1f fires/h" % (s0, s1, hours, len(fires) / hours))


def agg(xs, lab):
    if not xs:
        print("%-34s n 0" % lab)
        return
    nets = [m["mid_net"] for _, m in xs]
    print("%-34s n %4d pools %3d  mean %+6.2f%%  median %+6.2f%%  win %3.0f%%  traps %d  next leg up %3.0f%%  "
          "leg_between %d" % (lab, len(xs), len({f["pool"] for f, _ in xs}), 100 * statistics.fmean(nets),
                              100 * statistics.median(nets), 100 * sum(x > 0 for x in nets) / len(nets),
                              sum(m["trap"] for _, m in xs), 100 * sum(m["next_leg_up"] for _, m in xs) / len(xs),
                              sum(m["leg_between"] for _, m in xs)))


print("mid-to-mid after the 1% cost, by predicted leg (median of the 4 legs at the fire):")
for lo, hi in ((0.02, 0.03), (0.03, 0.04), (0.04, 0.05), (0.05, 9), (0.03, 9), (0.04, 9), (0.02, 9)):
    lab = "%g-%s%%" % (100 * lo, "inf" if hi == 9 else "%g" % (100 * hi))
    agg([(f, m) for f, m in done if lo <= f["pred_impact"] < hi], lab)
print("by gap: " + "  ".join("g%d n%d" % (g, sum(1 for f, _ in done if f["g"] == g)) for g in sorted({f["g"] for f in fires})))
agg([(f, m) for f, m in done if not m["leg_between"]], "study-exact (no leg before N)")
agg([(f, m) for f, m in done if f["early"]], "early g=1 fires")
print("last 15:")
for f, m in rows[-15:]:
    print("  %s N %s g %d pred %4.1f%% sol %6.1f  %s" % (
        f["pool"][:8], f["slot"], f["g"], 100 * f["pred_impact"], f["sol"] / 1e9,
        ("net %+.2f%% trap %s" % (100 * m["mid_net"], m["trap"])) if m else "pending"))
print("study reference (wash_rhythm --size, hold 3): 5%+ +6.1% median (n 99), 2-5% +0.9%, 1-2% -0.0%")
