"""Every closed 15 min fade trade since hourly coins were turned off (12-27, Jerome), read-only.

Books: every /data/drift* dir with a trades.jsonl (found by itself; drift_live first), each with its settings and
whether it runs. drift_fade15's dashboard label 'FADE 15 min (incl. recorder backfill ...)': its backfill.jsonl rows are
simulated, counted apart, never in the totals. The switch time is read from the live book's 'start' rows: the first start
after the last one that still ran hourly coins (min_interval_h < 4) or longs (side != short). Every book is cut at
that same time (--since overrides, unix s or YYYY-MM-DDTHH:MM UTC), so the books compare over one period.

Per trade: time (UTC), venue, coin, funding rate at entry, side, size $, net %, net $, the coin's funding interval NOW
(venue read; an interval can change over time, e.g. Bitget IOTX 8 h -> 1 h on 12-09) and flags: HOURLY (interval < 4 h
in a 4 h+ book), LONG (in a short-only book), MANUAL (addtrade.py rows), EST (close booked at mid, position closed
outside the book), CFG (the book's running config at entry allowed hourly coins or longs).
Totals per book, per venue, by side and hourly vs 4 h+: n, win %, mean %, median %, net $, worst, net without the best.
Also whether each book's run process is alive. Prints only; writes nothing.

    python3 fadecheck.py [--dirs /data/drift_live,/data/drift_live_paper,/data/drift_fade15] [--since ...] [--no-iv]
"""
import argparse
import calendar
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trader  # noqa: E402

LIVE_DIR = "/data/drift_live"


def find_dirs(root="/data"):
    """Every drift book on the machine: /data/drift* dirs holding a trades.jsonl, the live book first."""
    out = sorted(os.path.join(root, n) for n in os.listdir(root)
                 if n.startswith("drift") and os.path.isfile(os.path.join(root, n, "trades.jsonl")))
    return sorted(out, key=lambda d: (d != LIVE_DIR, d))


def side_name(sd):
    """Enter rows store side as -1 (short) / 1 (long); older rows may hold the word."""
    if isinstance(sd, (int, float)):
        return "short" if sd < 0 else "long" if sd > 0 else "?"
    return sd if sd in ("short", "long") else "?"


def cfg_ok(c):
    """True if a start row's config is short-only and 4 h+ only."""
    return (c.get("min_interval_h") or 0) >= 4 - 0.01 and c.get("side") == "short"


def switch_time(rows):
    starts = [r for r in rows if r.get("k") == "start"]
    bad = [r["t"] for r in starts if not cfg_ok(r.get("cfg") or {})]
    after = [r["t"] for r in starts if cfg_ok(r.get("cfg") or {}) and r["t"] > (max(bad) if bad else 0)]
    return (min(after) if after else None), starts


def cfg_at(starts, t):
    c = None
    for s in starts:
        if s["t"] <= t:
            c = s.get("cfg") or {}
    return c or {}


def parse_since(s):
    try:
        return float(s)
    except ValueError:
        return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M"))


def ts(t):
    return time.strftime("%m-%d %H:%M", time.gmtime(t))


def trades(d, since, ivs, no_iv):
    rows = trader.load(d)
    _, starts = switch_time(rows)
    ent = {r["id"]: r for r in rows if r.get("k") == "enter"}
    out = []
    for r in rows:
        if r.get("k") != "close" or r.get("net") is None or r.get("t", 0) < since:
            continue
        e = ent.get(r["id"], {})
        if (e.get("leg") or r.get("leg")) != "fade":
            continue
        v, sym = r["v"], r["sym"]
        if (v, sym) not in ivs:
            ivs[(v, sym)] = None if no_iv else trader.interval_h(v, sym)
        c = cfg_at(starts, e.get("t", r["t"]))
        usd = r.get("usd") or e.get("usd") or 0
        out.append({"t": r["t"], "v": v, "sym": sym, "f": e.get("f"), "side": side_name(e.get("side")), "usd": usd,
                    "net": r["net"], "pct": r.get("ret_pct", r["net"] / usd * 100 if usd else 0),
                    "iv": ivs[(v, sym)], "manual": bool(r.get("manual") or e.get("manual")), "est": bool(r.get("est")),
                    "mode": r.get("mode"), "why": r.get("why"), "cfg_bad": bool(c) and not cfg_ok(c)})
    return sorted(out, key=lambda x: x["t"]), starts


def stats_line(label, xs):
    if not xs:
        return f"  {label:<22} n 0"
    p = [x["pct"] for x in xs]
    nets = [x["net"] for x in xs]
    best = max(nets)
    worst = min(xs, key=lambda x: x["net"])
    return (f"  {label:<22} n {len(xs):>3}  win {sum(n > 0 for n in nets) / len(xs) * 100:3.0f}%  "
            f"mean {statistics.mean(p):+6.2f}%  median {statistics.median(p):+6.2f}%  net ${sum(nets):+9.2f}  "
            f"worst ${worst['net']:+8.2f} ({worst['sym']} {ts(worst['t'])})  ex-best ${sum(nets) - best:+9.2f}")


def iv_group(x):
    if x["iv"] is None:
        return "interval unknown"
    return "hourly (< 4 h)" if x["iv"] < 4 - 0.01 else "4 h+"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dirs", default="", help="comma list (default: every /data/drift* book, drift_live first)")
    ap.add_argument("--root", default="/data")
    ap.add_argument("--since", default=None)
    ap.add_argument("--no-iv", action="store_true", help="skip the venue interval reads")
    a = ap.parse_args()
    dirs = [x for x in a.dirs.split(",") if x] or find_dirs(a.root)
    print("books found: " + ", ".join(dirs))
    if a.since:
        since = parse_since(a.since)
        src = "--since"
    else:
        since, starts = switch_time(trader.load(dirs[0]))
        src = f"first start of {dirs[0]} after its last hourly/long config"
        print(f"{dirs[0]} start rows (UTC): " + "; ".join(
            f"{ts(s['t'])} {s.get('mode')} side={(s.get('cfg') or {}).get('side')} "
            f"min_iv={(s.get('cfg') or {}).get('min_interval_h')} lev={(s.get('cfg') or {}).get('lev')}"
            for s in starts[-12:]))
        if since is None:
            sys.exit("no short-only 4 h+ start row found; pass --since")
    print(f"\nSINCE {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(since))} ({src})\n")
    procs = trader.trader_procs()
    ivs = {}
    for d in dirs:
        xs, starts = trades(d, since, ivs, a.no_iv)
        live_cfgs = [cfg_at(starts, since)] + [s.get("cfg") or {} for s in starts if s["t"] > since]
        short_only = bool(starts) and all(c and cfg_ok(c) for c in live_cfgs)
        last = starts[-1] if starts else {}
        lc = last.get("cfg") or {}
        pids = procs.get("run:" + os.path.normpath(d), [])
        print("=" * 120)
        print(f"{d} [{trader.book_label(lc)}]: {'RUNNING pid ' + str(pids) if pids else 'NOT RUNNING'}; "
              f"last start {ts(last['t']) if last else '-'} mode={lc.get('mode')} dir={lc.get('dir')} "
              f"{last.get('mode')} side={lc.get('side')} min_iv={lc.get('min_interval_h')} thr={lc.get('thr')} "
              f"hourly_thr={lc.get('hourly_thr')} exit_s={lc.get('exit_s')} lev={lc.get('lev')} venues={lc.get('venues')}")
        print(f"{'time UTC':<12}{'venue':<8}{'coin':<14}{'f %':>8}{'side':>7}{'size $':>9}{'net %':>8}{'net $':>10}"
              f"{'iv h':>6}  flags")
        for x in xs:
            fl = []
            if short_only and x["iv"] is not None and x["iv"] < 4 - 0.01:
                fl.append("HOURLY")
            if short_only and x["side"] == "long":
                fl.append("LONG")
            if x["manual"]:
                fl.append("MANUAL")
            if x["est"]:
                fl.append("EST")
            if short_only and x["cfg_bad"]:
                fl.append("CFG")
            if x["why"] not in ("exit", "manual", None):
                fl.append(str(x["why"]))
            f = f"{x['f'] * 100:+.3f}" if isinstance(x["f"], (int, float)) else "?"   # f stored as a fraction
            iv = f"{x['iv']:g}" if x["iv"] else "?"
            print(f"{ts(x['t']):<12}{x['v']:<8}{x['sym']:<14}{f:>8}{x['side']:>7}{x['usd']:>9.0f}{x['pct']:>+8.2f}"
                  f"{x['net']:>+10.2f}{iv:>6}  {' '.join(fl)}")
        print(f"\nTOTALS {d}")
        print(stats_line("ALL", xs))
        for v in sorted({x["v"] for x in xs}):
            print(stats_line("venue " + v, [x for x in xs if x["v"] == v]))
        for s in ("short", "long"):
            print(stats_line("side " + s, [x for x in xs if x["side"] == s]))
        for g in ("4 h+", "hourly (< 4 h)", "interval unknown"):
            g_ = [x for x in xs if iv_group(x) == g]
            if g_:
                print(stats_line(g, g_))
                for s in ("short", "long"):
                    gs = [x for x in g_ if x["side"] == s]
                    if gs and len(gs) != len(g_):
                        print(stats_line(f"  {g} {s}", gs))
        man = [x for x in xs if x["manual"]]
        if man:
            print(stats_line("excl. manual", [x for x in xs if not x["manual"]]))
        bf = os.path.join(d, trader.BACKFILL_FILE)
        if os.path.exists(bf):
            rs = [r for r in trader.load_history(d)[0] if r.get("period") == trader.BACKFILL_PERIOD]
            bc = [r for r in rs if r.get("k") == "close" and r.get("net") is not None]
            late = [r for r in bc if r.get("t", 0) >= since]
            print(f"  recorder backfill ({trader.BACKFILL_FILE}, simulated before the book started, NOT in the totals "
                  f"above): {len(bc)} closes, last {ts(max(r['t'] for r in bc)) if bc else '-'}, "
                  f"{len(late)} inside this period" + (f", net ${sum(r['net'] for r in late):+.2f}" if late else ""))
        print()


if __name__ == "__main__":
    main()
