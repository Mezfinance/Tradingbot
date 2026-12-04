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
print("%-3s %-9s %-10s %10s %7s %7s %7s %8s %8s %-6s %5s %5s %5s %s" % ("#", "pool", "slot", "SOL", "fire%", "close%", "inband", "size", "mid_net%", "trap", "act10", "gap", "quiet", "note"))
groups = {}
nets, nets_in = [], []
for i, f in enumerate(fires, 1):
    m = mids.get((f["pool"], f["slot"]))
    close = m and m.get("move_close")
    inb = m and m.get("in_band_at_close")
    net = m and m.get("mid_net")
    act = f.get("act10")
    if act is not None and (f.get("watched_slots") or 0) < 10:
        act = None                                         # watched under 10 slots: count incomplete
    quiet = f["slot"] - f["prev_slot"] if f.get("prev_slot") else None   # slots since the pool's last push
    gap = f.get("prev_dip_gap")
    if net is not None:
        if act is not None:
            groups.setdefault("act10 >= 6" if act >= 6 else "act10 < 6", []).append(net)
        if quiet is not None:
            groups.setdefault("last push <= 2 slots before N" if quiet <= 2 else "last push > 2 slots before N", []).append(net)
        if "prev_dip_gap" in f:
            groups.setdefault("repeat dip <= 50 slots" if gap is not None and gap <= 50 else "first dip or > 50 slots", []).append(net)
        nets.append(net)
        if inb:
            nets_in.append(net)
    print("%-3d %-9s %-10s %10.1f %+7.1f %7s %7s %8.4f %8s %-6s %5s %5s %5s %s" % (
        i, f["pool"][:8], f["slot"], f["sol"] / 1e9, 100 * f["move_fire"],
        ("%+.1f" % (100 * close)) if close is not None else "-", inb if m else "-",
        f["size_lamports"] / 1e9, ("%+.2f" % (100 * net)) if net is not None else "-",
        m.get("trap") if m else "-", "-" if act is None else act, "-" if gap is None else gap,
        "-" if quiet is None else quiet, "pending" if not m else ""))
def agg(xs, lab):
    if xs:
        print("%s: n %d  mean %+.2f%%  median %+.2f%%  win %.0f%%  traps %d" % (lab, len(xs), 100 * statistics.fmean(xs), 100 * statistics.median(xs), 100 * sum(x > 0 for x in xs) / len(xs), sum(x <= -0.999 for x in xs)))
agg(nets, "all fires (mid-to-mid, after 1% cost)")
agg(nets_in, "still 20-30% down at the close of N (the study's own trades)")
for k in sorted(groups):
    agg(groups[k], "  " + k)
print("act10 = active slots in the 10 before N (new fires only, '-' if the pool was watched < 10 slots); "
      "gap = slots since the pool's previous 20%+ down push; quiet = slots since its last push (all fires)")
print("study reference: 20-30% down, N+1, hold 3 = +1.7% mean / +0.8% median, 55% wins")
