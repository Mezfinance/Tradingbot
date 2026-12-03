import json, sys, statistics, time
path = sys.argv[1] if len(sys.argv) > 1 else "/root/ls/prev2/dip-fires.jsonl"
fires, mids = [], {}
for line in open(path):
    try:
        r = json.loads(line)
    except ValueError:
        continue
    if r.get("kind") == "dip":
        fires.append(r)
    elif r.get("kind") == "dip_mid":
        mids[(r["pool"], r["slot"])] = r
print("fires %d, with a mid-to-mid result %d, pools %d" % (len(fires), sum((f["pool"], f["slot"]) in mids for f in fires), len({f["pool"] for f in fires})))
print("%-3s %-9s %-10s %10s %7s %7s %7s %8s %8s %-6s %s" % ("#", "pool", "slot", "SOL", "fire%", "close%", "inband", "size", "mid_net%", "trap", "note"))
nets, nets_in = [], []
for i, f in enumerate(fires, 1):
    m = mids.get((f["pool"], f["slot"]))
    close = m and m.get("move_close")
    inb = m and m.get("in_band_at_close")
    net = m and m.get("mid_net")
    if net is not None:
        nets.append(net)
        if inb:
            nets_in.append(net)
    print("%-3d %-9s %-10s %10.1f %+7.1f %7s %7s %8.4f %8s %-6s %s" % (
        i, f["pool"][:8], f["slot"], f["sol"] / 1e9, 100 * f["move_fire"],
        ("%+.1f" % (100 * close)) if close is not None else "-", inb if m else "-",
        f["size_lamports"] / 1e9, ("%+.2f" % (100 * net)) if net is not None else "-",
        m.get("trap") if m else "-", "pending" if not m else ""))
def agg(xs, lab):
    if xs:
        print("%s: n %d  mean %+.2f%%  median %+.2f%%  win %.0f%%  traps %d" % (lab, len(xs), 100 * statistics.fmean(xs), 100 * statistics.median(xs), 100 * sum(x > 0 for x in xs) / len(xs), sum(x <= -0.999 for x in xs)))
agg(nets, "all fires (mid-to-mid, after 1% cost)")
agg(nets_in, "still 20-30% down at the close of N (the study's own trades)")
print("study reference: 20-30% down, N+1, hold 3 = +1.7% mean / +0.8% median, 55% wins")
