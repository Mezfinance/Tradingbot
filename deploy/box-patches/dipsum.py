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
        age = f.get("age_s")
        if age is not None:                                # longwatch patch (12-04): pool age at the fire
            lab = ("age <= 4 min" if age <= 240 else "age 4-30 min" if age <= 1800 else
                   "age 30-120 min" if age <= 7200 else "age > 2 h")
            groups.setdefault(lab, []).append(net)
            groups.setdefault("passes trade filter" if f.get("trade_ok", True) else "not traded (%s)" % (f.get("skip_why") or "age"), []).append(net)
        mf = -f["move_fire"]                                   # 12-05: trigger widened to 20-50%
        groups.setdefault("fire 20-30% down" if mf < 0.3 else "fire 30-50% down" if mf < 0.5 else "fire 50%+ down",
                          []).append(net)
        if act is not None and act >= 6:
            groups.setdefault("busy (act10 >= 6) & fire %s" % ("20-30%" if mf < 0.3 else "30-50%+"), []).append(net)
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
agg(nets_in, "still inside the trigger band at the close of N (the study's own trades)")
for k in sorted(groups):
    agg(groups[k], "  " + k)
tp_rows = [m for m in mids.values() if "net_h1" in m]             # 12-05: early take-profit, mid-to-mid
if tp_rows:
    H = max(int(m.get("hold") or 3) for m in tp_rows)               # 12-10: the run's hold (3, or 10 for the hold-10 test)
    print("by hold (mid-to-mid after 1%% cost, same fires; hold %d = mid_net%% above)" % H)
    _ok = {(f["pool"], f["slot"]) for f in fires if f.get("trade_ok", True)
           and (f.get("act10") or 0) >= 6 and (f.get("watched_slots") or 0) >= 10}   # 12-11: busy = trade filter
    for lab, rows in (("all fires", tp_rows), ("passes trade filter (busy)", [m for m in tp_rows if (m["pool"], m["slot"]) in _ok])):
        print("  %s:" % lab)
        for h in sorted({2, 3, 4} | {H}):
            if h > H:
                continue
            agg([m["mid_net"] if h == int(m.get("hold") or 3) else m["net_h%d" % h]
                 for m in rows if h == int(m.get("hold") or 3) or ("net_h%d" % h) in m], "    hold %d" % h)
    print("early take-profit: sell at the end of N+1/N+2 once up >= x, else at the run's hold")
    for x in (0.01, 0.02, 0.03):
        out = []
        for m in tp_rows:
            v = next((m[k] for k in ("net_h1", "net_h2") if m[k] > -0.999 and m[k] >= x), m["mid_net"])
            out.append(v)
        agg(out, "  TP +%g%%" % (100 * x))
aged = [f for f in fires if f.get("age_s") is not None]
if aged:
    hrs = (max(f["slot"] for f in aged) - min(f["slot"] for f in aged)) * 0.4 / 3600   # ~0.4 s per slot
    old = sum(f["age_s"] > 240 for f in aged)
    print("since longwatch: %d fires (%d at age <= 4 min, %d older) over %.1f h" % (len(aged), len(aged) - old, old, hrs))
print("act10 = active slots in the 10 before N (new fires only, '-' if the pool was watched < 10 slots); "
      "gap = slots since the pool's previous 20%+ down push; quiet = slots since its last push (all fires)")
print("study reference: 20-30% down, N+1, hold 3 = +1.7% mean / +0.8% median, 55% wins; "
      "hold-10 test (sellbuy 12-10): 20%+ busy hold 10 +0.062 SOL/trade at 2% of pool")
