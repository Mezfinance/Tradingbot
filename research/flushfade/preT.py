"""Short (or long) in the last 1/2/3 minutes BEFORE a funding settlement, exit just before T (no funding paid or
received) or hold THROUGH T (funding booked) and exit at T+1/2/5/15 min (12-12, Jerome: 'look at shorting the last
minute, 2 minutes and 3 minutes before negative funding comes in and exiting before paying the funding', 'as well as
holding through the funding', '1 minute, 2 minutes, 5 minutes and 15 minutes', 'same with positive funding too').

  python3 preT.py --xv-dir /tmp/fx --live /tmp/fl/live.jsonl --out /tmp/fx/preT.txt     (helper fundrift)

Sources:
  BACKTEST (xv)  fundxv's 90 d files (xv_*.json, 1m bar opens T-60m..T+60m), cost = fee + half spread + impact at
                 --cap (fundxv/fundiv cost model, size = min(cap, 2% of the last hour's turnover)).
  RECORDER BAR   live recorder settlements (fundlive live.jsonl, 1m bar opens T-16m..T+61m), taker fees both sides.
  RECORDER BOOK  same settlements on the REAL order book reads ($size VWAP): entry at the T-60 s read (landed by
                 T-30 s), exit at the T-3 s read (landed by T-0.5 s, i.e. truly before T) or at T+60/120/300/900 s.
                 The recorder has no T-2m / T-3m book read, so book rows exist for the 1 min entry only.
'before T' on bars = the T bar's open (first trade at/after T): the closest a 1m bar gets; the BOOK -3 s row is the
honest version. Bybit (+-5 s) and MEXC (up to 15 s) are fuzzy about who holds at T, so a -3 s exit there may still
pay/receive funding.
Funding when held through T: P&L -= side x f (long pays positive f, short pays negative f), paid rate when known.
Splits: sign of funding x side x |f| bucket x entry -> exit; n, mean, median, win %, halves (H1/H2 by time), lo90 =
5th percentile of the mean over 500 day-block bootstrap resamples (Jerome: no trust if lo90 < 0).
Read-only, stdlib. Writes --out atomically (.tmp + os.replace) and prints it.
"""
import argparse
import io
import json
import os
import random
import statistics as stt
import sys
import time
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, "/tmp/fl", "/tmp/fx", "/data/drift"):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.append(p)
import fundxv  # noqa: E402

M = 60
ENTRIES = (3, 2, 1)                 # minutes before T
EXITS = (0, 1, 2, 5, 15)            # minutes after T; 0 = just before T (no funding)
SIDES = ((-1, "SHORT"), (1, "LONG"))


def buckets(thr):
    b = [(lo, hi) for lo, hi in ((0.3, 0.5), (0.5, 1.0), (1.0, 99.0)) if hi > thr]
    return [(max(lo, thr), hi) for lo, hi in b]


def blab(lo, hi):
    return f"|f| {lo:g}-{hi:g}%" if hi < 99 else f"|f| >= {lo:g}%"


def xlab(k, x, book=False):
    if book:
        return f"-1m -> {'-3s (before T)' if x == 0 else f'+{x}m (thru T)'}"
    return f"-{k}m -> {'T (before)' if x == 0 else f'+{x}m (thru T)'}"


def lo90(rows, reps=500, seed=7):
    """5th percentile of the trade mean over day-block bootstrap resamples. rows = [(net, T)]."""
    by = {}
    for x, T in rows:
        s = by.setdefault(int(T // 86400), [0.0, 0])
        s[0] += x
        s[1] += 1
    days = list(by.values())
    if len(days) < 3:
        return None
    rnd = random.Random(seed)
    means = []
    for _ in range(reps):
        tot = n = 0
        for _ in range(len(days)):
            s = days[rnd.randrange(len(days))]
            tot += s[0]
            n += s[1]
        means.append(tot / n if n else 0.0)
    means.sort()
    return means[int(0.05 * reps)]


def line(rows, mid):
    xs = [x for x, _ in rows]
    s = sorted(xs)
    h1 = [x for x, T in rows if T < mid]
    h2 = [x for x, T in rows if T >= mid]
    lo = lo90(rows)
    pc = lambda v: f"{v * 100:+6.2f}%" if v is not None else "   n/a "  # noqa: E731
    return (f"n {len(xs):4d} mean {pc(stt.mean(xs))} med {pc(s[len(s) // 2])} win {sum(x > 0 for x in xs) / len(xs) * 100:3.0f}%"
            f"  H1 {pc(stt.mean(h1) if h1 else None)} H2 {pc(stt.mean(h2) if h2 else None)}  lo90 {pc(lo)}",
            stt.mean(xs), lo, (stt.mean(h1) if h1 else None), (stt.mean(h2) if h2 else None))


def grid_from_bars(op, T, f, cost, side):
    """-> {(k, x): net} from 1m bar opens op {t: open}."""
    out = {}
    for k in ENTRIES:
        p0 = op.get(T - k * M)
        if not p0:
            continue
        for x in EXITS:
            p1 = op.get(T + x * M)
            if not p1:
                continue
            out[(k, x)] = side * (p1 / p0 - 1) - 2 * cost - (side * f if x > 0 else 0.0)
    return out


def add(cells, key, net, T):
    cells.setdefault(key, []).append((net, T))


def report(out, title, cells, mid, bks, book=False, min_n=20, summary=None):
    print(f"\n=== {title} ===", file=out)
    for sign in ("NEG", "POS"):
        for side, sl in SIDES:
            keys = [k for k in cells if k[0] == sign and k[1] == sl]
            if not keys:
                continue
            print(f"\n  {sign} funding, {sl} before T", file=out)
            for b in bks + [("ALL", None)]:
                bl = blab(*b) if b[0] != "ALL" else "all buckets"
                ks = sorted([k for k in keys if k[2] == bl], key=lambda k: (-k[3], k[4]))
                if not ks:
                    continue
                print(f"    {bl}", file=out)
                for k in ks:
                    txt, mean, lo, h1, h2 = line(cells[k], mid)
                    print(f"      {xlab(k[3], k[4], book):<22} {txt}", file=out)
                    if summary is not None and len(cells[k]) >= min_n and lo is not None and lo > 0 \
                            and (h1 or 0) > 0 and (h2 or 0) > 0:
                        summary.append((mean, f"{title[:34]:<34} {sign} {sl:<5} {bl:<14} {xlab(k[3], k[4], book):<22} {txt}"))


def run_xv(a, vset, label, out, summary):
    sys.path.insert(0, a.xv_dir)
    import flush
    ca = SimpleNamespace(fee=0.0, min_half_spread=a.min_half_spread, book_mult=1.0, turn_cap=a.turn_cap)
    evs, _ = fundxv.load(SimpleNamespace(dir=a.xv_dir, venues=vset, thr=a.thr, cap=a.cap, turn_cap=a.turn_cap))
    if not evs:
        print(f"\n=== BACKTEST {label}: no events ===", file=out)
        return
    bks = buckets(a.thr)
    cells = {}
    for e in evs:
        size = min(a.cap, a.turn_cap * e["turn60"]) if e["turn60"] > 0 else 0
        if size < 100:
            continue
        ca.fee = fundxv.FEES[e["v"]]
        c = 0.0 if a.gross else flush.cost_side(size, e["turn60"], None, ca)
        af = abs(e["f"]) * 100
        b = next((bb for bb in bks if bb[0] <= af < bb[1]), None)
        if not b:
            continue
        sign = "NEG" if e["f"] < 0 else "POS"
        for side, sl in SIDES:
            for (k, x), net in grid_from_bars(e["p"], e["T"], e["f"], c, side).items():
                add(cells, (sign, sl, blab(*b), k, x), net, e["T"])
                add(cells, (sign, sl, "all buckets", k, x), net, e["T"])
    t0, t1 = evs[0]["T"], evs[-1]["T"]
    n = {s: sum(1 for e in evs if (e["f"] < 0) == (s == "NEG")) for s in ("NEG", "POS")}
    title = f"BACKTEST {label}"
    print(f"\n{title}: {len(evs)} settlements |f| >= {a.thr:g}% (neg {n['NEG']}, pos {n['POS']}), "
          f"{time.strftime('%Y-%m-%d', time.gmtime(t0))} .. {time.strftime('%Y-%m-%d', time.gmtime(t1))}, "
          f"${a.cap:,.0f}/trade (<= 2% hour turnover), 1m bar opens, net of fee + spread + impact", file=out)
    report(out, title, cells, t0 + (t1 - t0) / 2, bks, summary=summary)


def run_rec(a, vset, label, out, summary):
    import fundlive
    snaps, done = fundlive.load(a.live)
    vs = vset.split(",")
    evs = sorted([e for e in done.values() if e["v"] in vs], key=lambda e: e["T"])
    bks = buckets(a.thr)
    bar, book = {}, {}
    used = 0
    for e in evs:
        f = e["f_paid"] if e.get("f_paid") is not None else e["f_pred"]
        af = abs(f) * 100
        b = next((bb for bb in bks if bb[0] <= af < bb[1]), None)
        if not b:
            continue
        used += 1
        sign = "NEG" if f < 0 else "POS"
        fee = 0.0 if a.gross else fundxv.FEES[e["v"]]
        T = e["T"]
        op = {int(t): o for t, o in (e.get("bars") or [])}
        S = snaps.get(e["id"], {})
        r_in = S.get(-60)
        r_in = r_in if r_in and r_in.get("t", 1e18) <= T - 30 else None
        for side, sl in SIDES:
            for (k, x), net in grid_from_bars(op, T, f, fee, side).items():
                add(bar, (sign, sl, blab(*b), k, x), net, T)
                add(bar, (sign, sl, "all buckets", k, x), net, T)
            p0 = fundlive.price(r_in, side, a.size)       # we buy (long) at the ask / sell (short) at the bid
            if not p0:
                continue
            for x, o in ((0, -3), (1, 60), (2, 120), (5, 300), (15, 900)):
                r = S.get(o)
                if not r or (o == -3 and r.get("t", 1e18) > T - 0.5):
                    continue
                p1 = fundlive.price(r, -side, a.size)
                if not p1:
                    continue
                net = side * (p1 / p0 - 1) - 2 * fee - (side * f if x > 0 else 0.0)
                add(book, (sign, sl, blab(*b), 1, x), net, T)
                add(book, (sign, sl, "all buckets", 1, x), net, T)
    if not used:
        print(f"\n=== RECORDER {label}: no settlements ===", file=out)
        return
    t0, t1 = evs[0]["T"], evs[-1]["T"]
    mid = t0 + (t1 - t0) / 2
    print(f"\nRECORDER {label}: {used} settlements |f| >= {a.thr:g}%, {time.strftime('%m-%d %H:%M', time.gmtime(t0))} .. "
          f"{time.strftime('%m-%d %H:%M', time.gmtime(t1))} UTC, paid funding where known", file=out)
    report(out, f"RECORDER BOOK {label} (${a.size:,} VWAP, real reads)", book, mid, bks, book=True, summary=summary)
    report(out, f"RECORDER BAR {label} (1m opens, taker fees)", bar, mid, bks, summary=summary)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--xv-dir", default="/tmp/fx")
    ap.add_argument("--live", default="/tmp/fl/live.jsonl")
    ap.add_argument("--out", default="/tmp/fx/preT.txt")
    ap.add_argument("--thr", type=float, default=0.3)
    ap.add_argument("--cap", type=float, default=2000)
    ap.add_argument("--size", type=int, default=2000, help="recorder book VWAP size (the recorder reads 2000/10000/30000)")
    ap.add_argument("--gross", action="store_true", help="no fees / spread model / impact (book rows keep their VWAP)")
    ap.add_argument("--min-half-spread", type=float, default=0.0003)
    ap.add_argument("--turn-cap", type=float, default=0.02)
    ap.add_argument("--sets", default="bitget,bybit;" + ",".join(fundxv.ACCOUNTS),
                    help="venue sets separated by ';' (first = live venues)")
    a = ap.parse_args(argv)
    out = io.StringIO()
    summary = []
    print(f"PRE-SETTLEMENT ENTRY: enter 1/2/3 min before T, exit before T (no funding) or hold through T (funding "
          f"booked) to +1/2/5/15 min; both funding signs, both sides; |f| >= {a.thr:g}%{' GROSS (no fees/impact)' if a.gross else ''}. "
          f"Built {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}", file=out)
    for vset in a.sets.split(";"):
        label = vset if len(vset) < 40 else "all accounts"
        if a.xv_dir and os.path.isdir(a.xv_dir):
            run_xv(a, vset, f"[{label}]", out, summary)
            print(f"  backtest {label} done", flush=True)
        if a.live and os.path.exists(a.live):
            run_rec(a, vset, f"[{label}]", out, summary)
            print(f"  recorder {label} done", flush=True)
    head = io.StringIO()
    print("\nPASSING CELLS (n >= 20, lo90 > 0, both halves > 0), best mean first:", file=head)
    for _, s in sorted(summary, key=lambda r: -r[0])[:40] or [(0, "  none")]:
        print("  " + s, file=head)
    txt = out.getvalue().split("\n", 1)
    body = txt[0] + "\n" + head.getvalue() + (txt[1] if len(txt) > 1 else "")
    tmp = a.out + ".tmp"
    with open(tmp, "w") as fh:
        fh.write(body)
    os.replace(tmp, a.out)
    print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
