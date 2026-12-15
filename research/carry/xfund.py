"""Cross-venue funding carry: the carry book without a borrow (12-14, Jerome: 'carry and perp-spot reversion are the
most clearly positive strategies from small capital; where else can we borrow, and how else can we use them?').

The carry book earns deeply negative funding by holding the perp LONG and hedging with a borrowed spot short; the
borrow is the wall (12-12: Bybit real supply ~$160-185/coin, Binance pool 0, Gate none). This replaces the borrowed
spot short with a SHORT PERP on another venue whose funding is less negative (or positive): long the perp where longs
are paid most, short the same coin's perp where shorts are paid most (or pay least). No borrow, no spot.
Net carry = (short venue's rate) - (long venue's rate), both as 'longs pay' rates. Price risk = the gap between two
perps of the same coin (small in normal times; can widen when funding diverges, which is priced with --price).

  python xfund.py fetch --dir ~/xfund --days 120      # funding history per coin per venue (public, read only);
                                                      # one file per venue DIR/xf_<venue>.json, saved every 25
                                                      # coins, a rerun resumes. --from-xv /tmp/fx reuses fundxv files
  python xfund.py study --dir ~/xfund > xfund.txt     # rules below; funding-only P&L
  python xfund.py study --dir ~/xfund --price > xfund_px.txt   # + entry/exit 1m opens per leg (cached, resumable
                                                      # DIR/xf_prices.json) so the perp-perp gap move is in the net

Rules (decided at each whole hour H from settled funding only, enter just after H, no look-ahead):
  trail_v = sum of venue v's settled rates in (H-24h, H], only for venues with >= 24 h of history (per day).
  L = venue with the lowest trail (longs paid most), S = highest trail (shorts paid most / pay least).
  SPREAD X:  enter when trail_S - trail_L >= X %/day (any coin).
  CARRY X:   enter when the long's trail_L <= -X %/day (the carry book's own entry, 2%/d) and spread >= X/2, i.e.
             the carry book's coins with a perp short instead of the borrowed spot.
  Exit at the first hour where the SAME pair's spread < EXIT x X (default 0.5), or after 30 d. One position per coin.
  Funding P&L = sum(-f_L) + sum(f_S) over settlements strictly after entry and up to exit.
  Cost = 2 legs x 2 fills x (taker fee + --half-spread, default 0.05%).
Report per rule: trades, per month, hold, funding / basis / net (mean, median), win, time halves, ex-top-3 coins,
venue pairs, top coins, worst 10, $/day at $1k per leg (capital ~ $2k at 1x isolated per leg). Also a DISPERSION
table: when some venue pays longs >= 2%/d, how far the best other venue's rate is from it (is funding the same
everywhere, as HAEDAL's -10.7% on every venue suggested?).
Caveats: settled funding only (no live rate); price path inside the hold is not checked (a 1x isolated short is
liquidated only on +100%, a higher-leverage leg sooner); fills at 1m opens, no depth.
"""
import argparse
import bisect
import json
import os
import statistics as stt
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "flushfade"))
import fundxv as X  # noqa: E402

DAY = 86400
H = 3600


def _save(path, obj):
    json.dump(obj, open(path + ".tmp", "w"))
    os.replace(path + ".tmp", path)


def fetch_venue(v, a):
    path = os.path.join(a.dir, f"xf_{v}.json")
    st = json.load(open(path)) if os.path.exists(path) else {"funding": {}, "turn": {}}
    if a.from_xv:
        xp = os.path.join(a.from_xv, f"xv_{v}.json")
        if os.path.exists(xp):
            xv = json.load(open(xp))
            for s, rows in xv.get("funding", {}).items():
                st["funding"].setdefault(s, rows)
            st["turn"].update(xv.get("turn", {}))
            _save(path, st)
            print(f"  {v}: {len(st['funding'])} coins copied from {xp}", flush=True)
    A = X.ADAPT[v]()
    t0 = int(time.time() - a.days * DAY)
    u = [r for r in A.universe() if r[1] >= a.min_turn]
    st["turn"].update({s: t for s, t in u})
    todo = [s for s, _ in u if s not in st["funding"]]
    print(f"  {v}: {len(u)} coins >= ${a.min_turn / 1e6:g}M/day, {len(todo)} to fetch", flush=True)
    for i, s in enumerate(todo, 1):
        st["funding"][s] = A.funding(s, t0)
        if i % 25 == 0 or i == len(todo):
            _save(path, st)
            print(f"  {v} funding {i}/{len(todo)}", flush=True)
    _save(path, st)
    print(f"{v} done: {len(st['funding'])} coins", flush=True)


def cmd_fetch(a):
    os.makedirs(a.dir, exist_ok=True)
    th = []
    for v in a.venues.split(","):
        def run(v=v):
            try:
                fetch_venue(v, a)
            except Exception as e:  # noqa: BLE001
                print(f"{v} FAILED {repr(e)[:200]}", flush=True)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        th.append(t)
    for t in th:
        t.join()
    print("fetch done", flush=True)
    return 0


class Series:
    """One venue's settlements for one coin: times, rates, prefix sums."""

    def __init__(self, sym, rows):
        rows = sorted((int(t), float(f)) for t, f in rows)
        self.sym = sym
        self.t = [t for t, _ in rows]
        self.f = [f for _, f in rows]
        self.cum = [0.0]
        for f in self.f:
            self.cum.append(self.cum[-1] + f)

    def window(self, a, b):
        """Sum of rates with a < t <= b."""
        i, j = bisect.bisect_right(self.t, a), bisect.bisect_right(self.t, b)
        return self.cum[j] - self.cum[i]

    def trail(self, h):
        if not self.t or self.t[0] > h - DAY:
            return None
        return self.window(h - DAY, h)


def load(a):
    data, turn = {}, {}
    for v in a.venues.split(","):
        path = os.path.join(a.dir, f"xf_{v}.json")
        if not os.path.exists(path):
            print(f"  {v}: no file, skipped")
            continue
        st = json.load(open(path))
        n = 0
        for s, rows in st["funding"].items():
            if len(rows) < 3:
                continue
            b = X.base_of(v, s)
            if v in data.get(b, {}):  # keep the more liquid contract of a duplicate base
                if st["turn"].get(s, 0) <= turn.get((b, v), 0):
                    continue
            data.setdefault(b, {})[v] = Series(s, rows)
            turn[(b, v)] = st["turn"].get(s, 0)
            n += 1
        print(f"  {v}: {n} coins")
    return data, turn


def simulate(data, a, kind, x):
    """x in fraction per day. Returns trades."""
    trades = []
    exit_x = x * a.exit_frac
    for b, vs in data.items():
        if len(vs) < 2:
            continue
        t_lo = min(s.t[0] for s in vs.values()) + DAY
        t_hi = max(s.t[-1] for s in vs.values())
        h = (t_lo // H + 1) * H
        pos = None
        while h <= t_hi:
            if pos:
                L, S, h0 = pos
                tl, ts = vs[L].trail(h), vs[S].trail(h)
                done = h - h0 >= a.max_days * DAY or (tl is not None and ts is not None and ts - tl < exit_x)
                if done or h + H > t_hi:
                    fund = -vs[L].window(h0, h) + vs[S].window(h0, h)
                    trades.append({"base": b, "L": L, "S": S, "t0": h0, "t1": h, "fund": fund,
                                   "censored": not done, "symL": vs[L].sym, "symS": vs[S].sym})
                    pos = None
                h += H
                continue
            tr = {v: s.trail(h) for v, s in vs.items()}
            tr = {v: r for v, r in tr.items() if r is not None}
            if len(tr) >= 2:
                L = min(tr, key=tr.get)
                S = max(tr, key=tr.get)
                spread = tr[S] - tr[L]
                ok = spread >= x if kind == "SPREAD" else (tr[L] <= -x and spread >= x / 2)
                if ok and L != S:
                    pos = (L, S, h)
            h += H
    return trades


def price_at(cache, A, v, sym, t, lock):
    k = f"{v}|{sym}|{t}"
    with lock:
        if k in cache:
            return cache[k]
    try:
        bs = A.bars(sym, t, t + 600)
        px = next((o for tt, o, _ in sorted(bs) if tt >= t and o > 0), None)
    except Exception:  # noqa: BLE001
        px = None
    with lock:
        cache[k] = px
    return px


def add_prices(trades, a):
    path = os.path.join(a.dir, "xf_prices.json")
    cache = json.load(open(path)) if os.path.exists(path) else {}
    lock = threading.Lock()
    need = {}
    for tr in trades:
        for leg in ("L", "S"):
            v, sym = tr[leg], tr["sym" + leg]
            for t in (tr["t0"] + 60, tr["t1"] + 60):
                k = f"{v}|{sym}|{t}"
                if k not in cache:
                    need.setdefault(v, set()).add((sym, t))
    print(f"prices: {sum(len(s) for s in need.values())} 1m opens to fetch "
          f"({', '.join(f'{v} {len(s)}' for v, s in need.items())}), cached {len(cache)}", flush=True)

    def run(v, items):
        A = X.ADAPT[v]()
        if v == "gate":
            A.universe()  # quanto multipliers for archive bars
        for i, (sym, t) in enumerate(sorted(items, key=lambda r: r[1]), 1):
            price_at(cache, A, v, sym, t, lock)
            if i % 50 == 0:
                with lock:
                    _save(path, cache)
                print(f"  {v} prices {i}/{len(items)}", flush=True)
    th = [threading.Thread(target=run, args=(v, it), daemon=True) for v, it in need.items()]
    for t in th:
        t.start()
    for t in th:
        t.join()
    _save(path, cache)
    for tr in trades:
        p = [cache.get(f"{tr[leg]}|{tr['sym' + leg]}|{t}") for leg in ("L", "S") for t in (tr["t0"] + 60, tr["t1"] + 60)]
        if all(p):
            tr["basis"] = (p[1] / p[0] - 1) - (p[3] / p[2] - 1)
        else:
            tr["basis"] = None


def cost(tr, a):
    return 2 * (X.FEES[tr["L"]] + a.half_spread / 100) + 2 * (X.FEES[tr["S"]] + a.half_spread / 100)


def stats_line(rows, days, a, label):
    if not rows:
        return f"  {label:<26} n    0"
    net = [r["net"] for r in rows]
    fund = [r["fund"] for r in rows]
    hold = [(r["t1"] - r["t0"]) / DAY for r in rows]
    usd = sum(net) * a.size
    bs = [r["basis"] for r in rows if r.get("basis") is not None]
    btxt = f" basis {100 * stt.mean(bs):+6.2f}/{100 * stt.median(bs):+6.2f}%" if bs else ""
    return (f"  {label:<26} n {len(rows):4d} ({len(rows) / days * 30:5.1f}/mo) hold {stt.median(hold):4.1f} d | "
            f"funding {100 * stt.mean(fund):+6.2f}%{btxt} | net {100 * stt.mean(net):+6.2f}% mean "
            f"{100 * stt.median(net):+6.2f}% med win {sum(n > 0 for n in net) / len(net):4.0%} | "
            f"${usd / days:7.1f}/d at ${a.size:,.0f}/leg")


def report_rule(trades, a, days, kind, x, priced):
    for tr in trades:
        b = tr.get("basis") if priced else None
        tr["net"] = tr["fund"] + (b if b is not None else 0) - cost(tr, a)
    use = [t for t in trades if not priced or t.get("basis") is not None]
    print(f"\n=== {kind} {100 * x:g}%/d (exit < {100 * x * a.exit_frac:g}%/d or {a.max_days} d)"
          + (f"  [priced legs only: {len(use)} of {len(trades)}]" if priced else "  [funding only]"))
    print(stats_line(use, days, a, "all"))
    if not use:
        return
    t_mid = sorted(t["t0"] for t in use)[len(use) // 2]
    print(stats_line([t for t in use if t["t0"] < t_mid], days / 2, a, "first half"))
    print(stats_line([t for t in use if t["t0"] >= t_mid], days / 2, a, "second half"))
    acc = set(X.ACCOUNTS)
    print(stats_line([t for t in use if t["L"] in acc and t["S"] in acc], days, a, "Jerome's venues both legs"))
    print(stats_line([t for t in use if not t["censored"]], days, a, "closed (not cut at end)"))
    by = {}
    for t in use:
        by[t["base"]] = by.get(t["base"], 0) + t["net"]
    top = sorted(by, key=by.get, reverse=True)
    print(stats_line([t for t in use if t["base"] not in top[:3]], days, a, f"without top 3 ({','.join(top[:3])})"))
    pairs = {}
    for t in use:
        pairs.setdefault(f"{t['L']}>{t['S']}", []).append(t["net"])
    print("  pairs (long>short): " + "  ".join(f"{k} {len(v)} {100 * stt.mean(v):+.1f}%"
                                               for k, v in sorted(pairs.items(), key=lambda kv: -len(kv[1]))[:10]))
    print("  top coins $: " + "  ".join(f"{b} {by[b] * a.size:+.0f}" for b in top[:8]))
    print("  worst 10:")
    for t in sorted(use, key=lambda t: t["net"])[:10]:
        bs = f"{100 * t['basis']:+.2f}%" if t.get("basis") is not None else "-"
        print(f"    {t['base']:<10} {t['L']}>{t['S']:<7} {time.strftime('%m-%d %H:%M', time.gmtime(t['t0']))} "
              f"hold {(t['t1'] - t['t0']) / DAY:4.1f} d funding {100 * t['fund']:+.2f}% basis {bs} net {100 * t['net']:+.2f}%")


def dispersion(data, a):
    """When some venue's 24 h trail pays longs >= 2%/d, where is the best other venue (highest trail)?"""
    rows = []
    for b, vs in data.items():
        if len(vs) < 2:
            continue
        t_lo = min(s.t[0] for s in vs.values()) + DAY
        t_hi = max(s.t[-1] for s in vs.values())
        for h in range((t_lo // H + 1) * H, t_hi + 1, 4 * H):
            tr = {v: s.trail(h) for v, s in vs.items()}
            tr = {v: r for v, r in tr.items() if r is not None}
            if len(tr) < 2:
                continue
            L = min(tr, key=tr.get)
            if tr[L] > -0.02:
                continue
            best = max(r for v, r in tr.items() if v != L)
            rows.append((b, tr[L], best, len(tr)))
    print(f"\n=== DISPERSION: coin-times (every 4 h) where a venue pays longs >= 2%/d over 24 h: {len(rows)} "
          f"on {len({r[0] for r in rows})} coins")
    if not rows:
        return
    gaps = [r[2] - r[1] for r in rows]
    for lo in (0.005, 0.01, 0.02, 0.03, 0.05):
        print(f"  best other venue at least {100 * lo:g}%/d less negative: {sum(g >= lo for g in gaps) / len(gaps):4.0%}")
    print(f"  median spread {100 * stt.median(gaps):.2f}%/d, median long trail {100 * stt.median(r[1] for r in rows):.2f}%/d, "
          f"median venues per coin {stt.median(r[3] for r in rows):g}")
    print(f"  best other venue POSITIVE (shorts paid both sides): {sum(r[2] > 0 for r in rows) / len(rows):.0%}")


def cmd_study(a):
    data, _ = load(a)
    allt = [t for vs in data.values() for s in vs.values() for t in s.t[:1] + s.t[-1:]]
    if not allt:
        print("no data")
        return 1
    days = max((max(allt) - min(allt)) / DAY, 1)
    print(f"cross-venue funding carry: {len(data)} coins, {sum(len(v) >= 2 for v in data.values())} on 2+ venues, "
          f"{days:.0f} d, venues {a.venues}, cost/fill = taker fee + {a.half_spread}% half spread")
    dispersion(data, a)
    for kind, xs in (("CARRY", a.carry), ("SPREAD", a.spread)):
        for x in [float(s) / 100 for s in xs.split(",") if s]:
            trades = simulate(data, a, kind, x)
            if a.price and trades:
                add_prices(trades, a)
            report_rule(trades, a, days, kind, x, a.price)
    return 0


def main(argv=None):
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("fetch", "study"):
        q = sub.add_parser(name)
        q.add_argument("--dir", default=os.path.expanduser("~/xfund"))
        q.add_argument("--venues", default="bybit,gate,mexc,okx,hl,bitget,binance")
    f = sub.choices["fetch"]
    f.add_argument("--days", type=int, default=120)
    f.add_argument("--min-turn", type=float, default=1e6)
    f.add_argument("--from-xv", default="")
    s = sub.choices["study"]
    s.add_argument("--carry", default="1,2,3")
    s.add_argument("--spread", default="1,2,3")
    s.add_argument("--exit-frac", type=float, default=0.5)
    s.add_argument("--max-days", type=float, default=30)
    s.add_argument("--half-spread", type=float, default=0.05)
    s.add_argument("--size", type=float, default=1000)
    s.add_argument("--price", action="store_true")
    a = p.parse_args(argv)
    return cmd_fetch(a) if a.cmd == "fetch" else cmd_study(a)


if __name__ == "__main__":
    sys.exit(main())
