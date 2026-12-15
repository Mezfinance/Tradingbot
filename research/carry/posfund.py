"""Positive-funding cash-and-carry on every venue (12-15, Jerome: 'pull the data to see what we can do on the positive
side'). No borrow: BUY SPOT and SHORT THE PERP on the venue whose funding pays shorts most; earn the funding.

Earlier coverage (12-03 carry backtest / basis_check): Bybit only, entry >= 1%/d only: ~10 events/mo, hedged loses.
This run: every venue in the xfund funding files, entry thresholds down to normal funding (0.03%/d ~ 11%/yr).

  python posfund.py probe  --dir ~/xfund          # one spot 1m price per spot venue (check the adapters first)
  python posfund.py study  --dir ~/xfund > pos.txt            # funding only (fast)
  python posfund.py study  --dir ~/xfund --price > pos_px.txt # + spot/perp 1m opens at entry/exit (basis), cached
                                                              # DIR/pf_prices.json, saved every 50, rerun resumes
Uses the funding files from `xfund.py fetch` (DIR/xf_<venue>.json, ~120 d, 7 venues).

Rule (decided each whole hour H from settled funding only, enter just after H):
  trail_v = sum of venue v's settled rates in (H-24h, H] (per day; venue needs >= 24 h of history).
  S = venue with the highest trail (among --perp-venues). Enter when trail_S >= X %/day.
  Exit at the first hour where trail_S < EXIT x X (default 0.5), or after 30 d. One position per coin.
  Funding P&L = sum of S's settled rates strictly after entry up to exit (a short receives positive funding).
  Spot leg: bought on the first spot venue (S's own spot if listed, then bybit, binance, okx, bitget) with a 1m price
  at entry+60 s and exit+60 s; basis = spot return - perp return (units cancel, so 1000-prefix perps are fine).
  Cost = perp 2 x (taker + half spread) + spot 2 x (--spot-fee 0.1% + half spread).
Report per X: trades, hold, funding / basis / net, win, halves, ex-top-3 coins, perp leg on Jerome's venues, $/day at
$1k per leg (capital $2k at 1x: spot $1k + perp margin $1k), a FIXED BOOK ($10k, $1k per leg, max 5 positions, first
come) with $/day and %/yr, top coins, worst 10.
Caveats: 1m opens, no historical depth (spot depth on small alts is the real cap, see the carry depth lesson);
a 1x isolated short is liquidated only on +100%; spot may sit on a different venue than the perp (two accounts).
"""
import argparse
import json
import os
import statistics as stt
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import xfund as XF  # noqa: E402

X = XF.X
DAY, H = XF.DAY, XF.H
SPOT_ORDER = ["bybit", "binance", "okx", "bitget"]


def _rows(j, *path):
    for k in path:
        j = (j or {}).get(k) if isinstance(j, dict) else None
    return j or []


def spot_bars(v, base, t):
    """[(ts, open)] 1m spot bars from t to t+600 s (public)."""
    a, b = int(t), int(t) + 600
    if v == "bybit":
        j = X.http(f"https://api.bybit.com/v5/market/kline?category=spot&symbol={base}USDT&interval=1"
                   f"&start={a * 1000}&end={b * 1000}&limit=20", gap=X.GAPS["bybit"])
        return [(int(r[0]) // 1000, X.f_(r[1])) for r in _rows(j, "result", "list")]
    if v == "binance":
        j = X.http(f"https://api.binance.com/api/v3/klines?symbol={base}USDT&interval=1m&startTime={a * 1000}"
                   f"&endTime={b * 1000}&limit=20", gap=X.GAPS["binance"])
        return [(int(r[0]) // 1000, X.f_(r[1])) for r in (j if isinstance(j, list) else [])]
    if v == "okx":
        j = X.http(f"https://www.okx.com/api/v5/market/history-candles?instId={base}-USDT&bar=1m"
                   f"&after={(b + 60) * 1000}&limit=20", gap=X.GAPS["okx"])
        return [(int(r[0]) // 1000, X.f_(r[1])) for r in _rows(j, "data")]
    if v == "bitget":
        j = X.http(f"https://api.bitget.com/api/v2/spot/market/history-candles?symbol={base}USDT&granularity=1min"
                   f"&endTime={(b + 60) * 1000}&limit=20", gap=X.GAPS["bitget"])
        return [(int(r[0]) // 1000, X.f_(r[1])) for r in _rows(j, "data")]
    return []


def first_open(bars, t):
    return next((o for tt, o in sorted(bars) if tt >= t and o > 0), None)


def simulate(data, a, x, venues):
    trades = []
    ex = x * a.exit_frac
    for b, vs in data.items():
        vs = {v: s for v, s in vs.items() if v in venues}
        if not vs:
            continue
        t_lo = min(s.t[0] for s in vs.values()) + DAY
        t_hi = max(s.t[-1] for s in vs.values())
        h, pos = (t_lo // H + 1) * H, None
        while h <= t_hi:
            if pos:
                S, h0 = pos
                ts = vs[S].trail(h)
                done = h - h0 >= a.max_days * DAY or (ts is not None and ts < ex)
                if done or h + H > t_hi:
                    trades.append({"base": b, "S": S, "symS": vs[S].sym, "t0": h0, "t1": h,
                                   "fund": vs[S].window(h0, h), "censored": not done})
                    pos = None
            else:
                tr = {v: s.trail(h) for v, s in vs.items()}
                tr = {v: r for v, r in tr.items() if r is not None}
                if tr:
                    S = max(tr, key=tr.get)
                    if tr[S] >= x:
                        pos = (S, h)
            h += H
    return trades


def add_prices(trades, a):
    path = os.path.join(a.dir, "pf_prices.json")
    cache = json.load(open(path)) if os.path.exists(path) else {}
    lock = threading.Lock()
    perp_need, spot_need = {}, {}
    for tr in trades:
        for t in (tr["t0"] + 60, tr["t1"] + 60):
            k = f"P|{tr['S']}|{tr['symS']}|{t}"
            if k not in cache:
                perp_need.setdefault(tr["S"], set()).add((tr["symS"], t))
            for v in [tr["S"]] + [s for s in SPOT_ORDER if s != tr["S"]]:
                if v not in SPOT_ORDER:
                    continue
                k = f"S|{v}|{tr['base']}|{t}"
                if k not in cache:
                    spot_need.setdefault(v, set()).add((tr["base"], t))
    print(f"prices: perp {sum(map(len, perp_need.values()))}, spot {sum(map(len, spot_need.values()))} to fetch, "
          f"cached {len(cache)}", flush=True)

    def save():
        with lock:
            XF._save(path, dict(cache))

    def run_perp(v, items):
        A = X.ADAPT[v]()
        if v == "gate":
            A.universe()
        for i, (sym, t) in enumerate(sorted(items, key=lambda r: r[1]), 1):
            try:
                px = next((o for tt, o, _ in sorted(A.bars(sym, t, t + 600)) if tt >= t and o > 0), None)
            except Exception:  # noqa: BLE001
                px = None
            with lock:
                cache[f"P|{v}|{sym}|{t}"] = px
            if i % 50 == 0:
                save()
                print(f"  perp {v} {i}/{len(items)}", flush=True)

    def run_spot(v, items):
        empty = {}  # base -> empty replies; 3 in a row = no spot market on this venue, skip the rest
        for i, (base, t) in enumerate(sorted(items, key=lambda r: r[1]), 1):
            px = None
            if empty.get(base, 0) < 3:
                try:
                    bars = spot_bars(v, base, t)
                    px = first_open(bars, t)
                    empty[base] = 0 if bars else empty.get(base, 0) + 1
                except Exception:  # noqa: BLE001
                    px = None
            with lock:
                cache[f"S|{v}|{base}|{t}"] = px
            if i % 50 == 0:
                save()
                print(f"  spot {v} {i}/{len(items)}", flush=True)
    th = [threading.Thread(target=run_perp, args=kv, daemon=True) for kv in perp_need.items()]
    th += [threading.Thread(target=run_spot, args=kv, daemon=True) for kv in spot_need.items()]
    for t in th:
        t.start()
    for t in th:
        t.join()
    save()
    for tr in trades:
        t0, t1 = tr["t0"] + 60, tr["t1"] + 60
        p0, p1 = cache.get(f"P|{tr['S']}|{tr['symS']}|{t0}"), cache.get(f"P|{tr['S']}|{tr['symS']}|{t1}")
        tr["basis"], tr["spotv"] = None, None
        if not (p0 and p1):
            continue
        for v in [tr["S"]] + [s for s in SPOT_ORDER if s != tr["S"]]:
            s0, s1 = cache.get(f"S|{v}|{tr['base']}|{t0}"), cache.get(f"S|{v}|{tr['base']}|{t1}")
            if s0 and s1:
                tr["basis"], tr["spotv"] = (s1 / s0 - 1) - (p1 / p0 - 1), v
                break


def cost(tr, a):
    hs = a.half_spread / 100
    return 2 * (X.FEES[tr["S"]] + hs) + 2 * (a.spot_fee / 100 + hs)


def line(rows, days, a, label):
    if not rows:
        return f"  {label:<30} n    0"
    net = [r["net"] for r in rows]
    hold = [(r["t1"] - r["t0"]) / DAY for r in rows]
    bs = [r["basis"] for r in rows if r.get("basis") is not None]
    btxt = f" basis {100 * stt.mean(bs):+6.2f}/{100 * stt.median(bs):+6.2f}%" if bs else ""
    return (f"  {label:<30} n {len(rows):5d} ({len(rows) / days * 30:6.1f}/mo) hold {stt.median(hold):4.1f} d | "
            f"funding {100 * stt.mean(r['fund'] for r in rows):+6.2f}%{btxt} | net {100 * stt.mean(net):+6.2f}% mean "
            f"{100 * stt.median(net):+6.2f}% med win {sum(n > 0 for n in net) / len(net):4.0%} | "
            f"${sum(net) * a.size / days:7.1f}/d at ${a.size:,.0f}/leg")


def book(rows, days, a):
    """Fixed book: a.book $, a.size per leg (2 x size capital per position), first come, skip when full."""
    slots = int(a.book // (2 * a.size))
    open_, pnl, taken = [], 0.0, 0
    for r in sorted(rows, key=lambda r: r["t0"]):
        open_ = [t1 for t1 in open_ if t1 > r["t0"]]
        if len(open_) < slots:
            open_.append(r["t1"])
            pnl += r["net"] * a.size
            taken += 1
    return (f"  FIXED BOOK ${a.book:,.0f} ({slots} x ${a.size:,.0f}/leg): {taken} of {len(rows)} trades taken, "
            f"${pnl / days:,.1f}/day, {100 * pnl / a.book / days * 365:+.0f}%/yr")


def report(trades, a, days, x, priced, label):
    for tr in trades:
        b = tr.get("basis") if priced else None
        tr["net"] = tr["fund"] + (b or 0) - cost(tr, a)
    use = [t for t in trades if not priced or t.get("basis") is not None]
    print(f"\n=== POS {100 * x:g}%/d {label} (exit < {100 * x * a.exit_frac:g}%/d or {a.max_days:g} d)"
          + (f"  [priced: {len(use)} of {len(trades)}]" if priced else "  [funding only]"))
    print(line(use, days, a, "all"))
    if not use:
        return
    mid = sorted(t["t0"] for t in use)[len(use) // 2]
    print(line([t for t in use if t["t0"] < mid], days / 2, a, "first half"))
    print(line([t for t in use if t["t0"] >= mid], days / 2, a, "second half"))
    print(line([t for t in use if not t["censored"]], days, a, "closed (not cut at end)"))
    by = {}
    for t in use:
        by[t["base"]] = by.get(t["base"], 0) + t["net"]
    top = sorted(by, key=by.get, reverse=True)
    print(line([t for t in use if t["base"] not in top[:3]], days, a, f"without top 3 ({','.join(top[:3])})"))
    print(book(use, days, a))
    print(book([t for t in use if t["base"] not in top[:3]], days, a).replace("FIXED BOOK", "FIXED BOOK ex-top3"))
    if priced:
        sv = {}
        for t in use:
            sv.setdefault(t["spotv"], []).append(t["net"])
        print("  spot venue: " + "  ".join(f"{k} {len(v)} {100 * stt.mean(v):+.2f}%" for k, v in sv.items()))
    pv = {}
    for t in use:
        pv.setdefault(t["S"], []).append(t["net"])
    print("  perp venue: " + "  ".join(f"{k} {len(v)} {100 * stt.mean(v):+.2f}%"
                                       for k, v in sorted(pv.items(), key=lambda kv: -len(kv[1]))))
    print("  top coins $: " + "  ".join(f"{b} {by[b] * a.size:+.0f}" for b in top[:8]))
    print("  worst 10:")
    for t in sorted(use, key=lambda t: t["net"])[:10]:
        bs = f"{100 * t['basis']:+.2f}%" if t.get("basis") is not None else "-"
        print(f"    {t['base']:<10} {t['S']:<7} {time.strftime('%m-%d %H:%M', time.gmtime(t['t0']))} "
              f"hold {(t['t1'] - t['t0']) / DAY:4.1f} d funding {100 * t['fund']:+.2f}% basis {bs} net {100 * t['net']:+.2f}%")


def cmd_study(a):
    data, _ = XF.load(a)
    allt = [t for vs in data.values() for s in vs.values() for t in s.t[:1] + s.t[-1:]]
    if not allt:
        print("no data")
        return 1
    days = max((max(allt) - min(allt)) / DAY, 1)
    print(f"positive-funding carry (buy spot, short perp): {len(data)} coins, {days:.0f} d, venues {a.venues}, "
          f"cost/fill = fee + {a.half_spread}% half spread, spot fee {a.spot_fee}%")
    sets = [("all perp venues", set(a.venues.split(","))),
            ("perp on Jerome's venues", set(a.venues.split(",")) & set(X.ACCOUNTS))]
    for x in [float(s) / 100 for s in a.thr.split(",") if s]:
        for label, vset in sets:
            trades = simulate(data, a, x, vset)
            if a.price and trades:
                add_prices(trades, a)
            report(trades, a, days, x, a.price, label)
    print("POSFUND DONE")
    return 0


def cmd_probe(a):
    t = int(time.time()) // 60 * 60 - 3600
    for v in SPOT_ORDER:
        try:
            bars = spot_bars(v, "BTC", t)
            print(f"  spot {v}: {len(bars)} bars, BTC open {first_open(bars, t)}")
        except Exception as e:  # noqa: BLE001
            print(f"  spot {v}: FAILED {repr(e)[:150]}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("study", "probe"):
        q = sub.add_parser(name)
        q.add_argument("--dir", default=os.path.expanduser("~/xfund"))
        q.add_argument("--venues", default="bybit,gate,mexc,okx,hl,bitget,binance")
    s = sub.choices["study"]
    s.add_argument("--thr", default="0.03,0.1,0.2,0.5,1,2")
    s.add_argument("--exit-frac", type=float, default=0.5)
    s.add_argument("--max-days", type=float, default=30)
    s.add_argument("--half-spread", type=float, default=0.05)
    s.add_argument("--spot-fee", type=float, default=0.1)
    s.add_argument("--size", type=float, default=1000)
    s.add_argument("--book", type=float, default=10000)
    s.add_argument("--price", action="store_true")
    a = p.parse_args(argv)
    return cmd_study(a) if a.cmd == "study" else cmd_probe(a)


if __name__ == "__main__":
    sys.exit(main())
