"""Month-by-month drill-down of chosen half-years of a Strategy 1 trade list (12-14, Jerome: the 4-year run shows
2024H2 negative while the 2-year deck run had it positive; why, and what are the worst trades?).
For each half in --halves (default 2023H2,2024H2) prints:
  one row per month: trades, mean / median net, win %, book return that month (s1_capacity.replay, $300k Bybit + Gate,
  compounded, raw and 3/4 edge, same method as s1_halves.py);
  every trade of the half, worst first: entry UTC, key (group:coin), net, short leg, funding, worst move against
  (intra-hold), whether OI was estimated, whether the 1x isolated book LIQUIDATES it (hourly close x 1.05 >= +97.5%;
  the book then loses the margin, never more), and with --old whether the same key is in the old trade list
  (old net shown) or NEW.
With --old FILE also compares the overlap window (old list's first trade .. --to, default 2024-12-31): keys only in
old, only in new, and common keys whose net moved by > 1 point.
Writes OUT (atomic) and prints it.
Run: python s1_detail.py TRADES [--old data/s1_trades.json.gz] [--halves 2023H2,2024H2] [--to 2024-12-31] [--out detail.txt]"""
import calendar, os, statistics, sys, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import s1_capacity as C
from s1_sizing import sets
from s1_halves import load, half_of, edge_paths, H

def opt(name, default):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else default

def month_of(ts): return time.strftime("%Y-%m", time.gmtime(ts))

def month_returns(tr, P, nav0, m):
    r = C.replay(tr, P, nav0, 1, None, m, True)
    start = min(int(t["ts"]) // H for t in tr); by = {}; prev = nav0
    for i, v in enumerate(r["navs"]):
        mo = month_of((start + i) * H)
        d = by.setdefault(mo, [prev, v]); d[1] = v; prev = v
    return {mo: e / s - 1 for mo, (s, e) in by.items()}

def liquidated(t):
    return any((1 + r) * (1 + C.WICK) - 1 >= 1.0 - C.MMR for h, r in t["path"] if int(h) <= 168)

def pct(x): return f"{x * 100:+.1f}" if x is not None else "   -"

def main():
    args = [a for i, a in enumerate(sys.argv[1:], 1) if not a.startswith("--") and not sys.argv[i - 1].startswith("--")]
    path = args[0] if args else "cex/s1_trades.json"
    halves = opt("--halves", "2023H2,2024H2").split(",")
    oldp, out, nav = opt("--old", None), opt("--out", "detail.txt"), float(opt("--nav", "3e5"))
    to = calendar.timegm(time.strptime(opt("--to", "2024-12-31"), "%Y-%m-%d")) + 86400
    tr = sets(load(path))["live four (now)"]
    P = C.prep(tr)
    raw = month_returns(tr, P, nav, 0.5); q3 = month_returns(tr, edge_paths(P, 0.75), nav, 0.5)
    old = {t["key"]: t for t in sets(load(oldp))["live four (now)"]} if oldp else {}
    L = [f"{len(tr)} trades in {path}" + (f"; old list {oldp}: {len(old)} trades" if old else "")]
    for h in halves:
        g = sorted([t for t in tr if half_of(t["ts"]) == h], key=lambda t: t["ts"])
        L += ["", f"=== {h}: {len(g)} trades ===",
              f"{'month':8} {'n':>3} {'mean%':>7} {'med%':>6} {'win%':>5} {'book raw%':>10} {'book 3/4%':>10}"]
        mos = sorted({month_of(t["ts"]) for t in g} | {mo for mo in raw if half_of(calendar.timegm(time.strptime(mo, "%Y-%m"))) == h})
        for mo in mos:
            x = [t["net"] * 100 for t in g if month_of(t["ts"]) == mo]
            st = (f"{statistics.mean(x):>+7.1f} {statistics.median(x):>+6.1f} {sum(v > 0 for v in x) / len(x) * 100:>5.0f}" if x
                  else f"{'':>7} {'':>6} {'':>5}")
            L.append(f"{mo:8} {len(x):>3} {st} {raw.get(mo, 0) * 100:>+10.1f} {q3.get(mo, 0) * 100:>+10.1f}")
        L += ["", f"{'entry UTC':16} {'key':28} {'net%':>7} {'short%':>7} {'fund%':>6} {'worst%':>7} OIest LIQ  " + ("old net%" if old else "")]
        for t in sorted(g, key=lambda t: t["net"]):
            o = old.get(t["key"])
            L.append(f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(t['ts'])):16} {t['key'].rsplit(':', 1)[0]:28} {pct(t['net']):>7} "
                     f"{pct(t.get('short')):>7} {pct(t.get('funding')):>6} {pct(t.get('worst')):>7} {'est' if t.get('oi_est') else '   ':5} "
                     f"{'LIQ' if liquidated(t) else '   '}  " + ((pct(o['net']) if o else "NEW") if old else ""))
    if old:
        lo = min(t["ts"] for t in old.values())
        new = {t["key"]: t for t in tr if lo <= t["ts"] < to}; oldw = {k: t for k, t in old.items() if t["ts"] < to}
        only_o = sorted(set(oldw) - set(new), key=lambda k: oldw[k]["ts"]); only_n = sorted(set(new) - set(oldw), key=lambda k: new[k]["ts"])
        moved = [k for k in set(new) & set(oldw) if abs(new[k]["net"] - oldw[k]["net"]) > 0.01]
        f = lambda d: f"n {len(d)}, mean {statistics.mean([t['net'] for t in d.values()]) * 100:+.1f}%" if d else "n 0"
        L += ["", f"=== overlap {time.strftime('%Y-%m-%d', time.gmtime(lo))} .. {time.strftime('%Y-%m-%d', time.gmtime(to - 86400))}: "
              f"old {f(oldw)} | new {f(new)} | common {len(set(new) & set(oldw))} ===",
              "only in OLD: " + (", ".join(f"{k.rsplit(':', 1)[0]} {pct(oldw[k]['net'])}" for k in only_o) or "none"),
              "only in NEW: " + (", ".join(f"{k.rsplit(':', 1)[0]} {pct(new[k]['net'])}" for k in only_n) or "none"),
              "net moved > 1 pt: " + (", ".join(f"{k.rsplit(':', 1)[0]} {pct(oldw[k]['net'])}->{pct(new[k]['net'])}" for k in moved) or "none")]
    txt = "\n".join(L) + "\n"
    tmp = out + ".tmp"; open(tmp, "w").write(txt); os.replace(tmp, out)
    print(txt)

if __name__ == "__main__":
    main()
