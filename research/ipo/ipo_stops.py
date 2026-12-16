#!/usr/bin/env python3
"""IPO short follow-up (12-15, Jerome 'sure, let's test that one'): larger deals only, late entry, fixed ~6-month exit,
stop sweep, borrow rows, half-years, leave-one-year-out and a 1x-NAV book. Reads the bars ipo_short.py already saved
(no fetching). Stdlib, Python 3.9+.

  python3 research/ipo/ipo_stops.py --dir ~/ipo            -> ~/ipo/stops.txt

Rule: short IPOs whose deal size >= --min-usd ($M, default 100) at the close of trading day 21 or 63 (d21close /
d63close), cover at the close of bar 125 (trading day 126, ~6 months after listing; a 120-bar capped file covers at its
last bar, ~day 120; a delisted ticker covers at its last close; an IPO still short of the exit is skipped).
Stops: none (1x: high >= 2x entry = -100%), +30 / +50 / +75 % adverse: the first bar whose high reaches entry x (1+s)
covers at max(that bar's open, the stop price) (a gap through the stop fills at the open), loss floor -100%.
Net = short return - cost (0.3% round trip) - borrow %/yr x calendar days held / 365.
Book: fixed NAV, each trade min(--size % NAV, --adv-pct % of 5-day median $ volume), total open notional capped at 1x NAV
(a trade gets what room is left, skipped under $1k), P&L booked at the cover date; prints $/yr, %/yr (simple),
trades taken / cut / skipped, max drawdown of realized P&L as % of NAV.
"""
import argparse
import datetime as dt
import math
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ipo_short as S  # noqa: E402

ENTRIES_ALL = {"d2open": None, "d3close": 2, "d5close": 4, "d10close": 9, "d21close": 20, "d63close": 62}
ENTRIES = [("d21close", 20), ("d63close", 62)]
STOPS = [None, 0.30, 0.50, 0.75]
BORROWS = [0, 20, 50]
KEYB = 20  # borrow used for the year / leave-one-year-out table
EXIT = S.EXIT6M  # bar 125
CAP_NAVS = [1e6, 2e6, 3e6, 5e6, 10e6, 20e6, 30e6, 50e6, 100e6]


def load(d, min_usd, max_usd=0):
    out = []
    for r in S.universe(d):
        if r["spac"]:
            continue
        if not (r["usd"] == r["usd"] and r["usd"] >= min_usd * 1e6):
            continue
        if max_usd and r["usd"] >= max_usd * 1e6:
            continue  # bucket cap (--max-usd)
        p = f"{d}/bars/{r['t']}_{r['date']}.json"
        if not os.path.exists(p):
            continue
        js = S.json.load(open(p)); bars = js["bars"]
        if not bars:
            continue
        if not (0 <= (dt.date.fromisoformat(bars[0][0]) - dt.date.fromisoformat(r["date"])).days <= 7):
            continue
        r["bars"] = bars; r["nb"] = js.get("nb", 120)
        out.append(r)
    out.sort(key=lambda r: r["date"])
    return out


def trade(r, i, stop, cost):
    """Gross short trade from the close of bar i to the 6-month exit; returns dict without borrow, or None."""
    bars = r["bars"]
    if len(bars) <= i:
        return None
    j = EXIT; ended = False
    if j >= len(bars):
        if len(bars) >= r["nb"]:
            j = len(bars) - 1  # capped fetch: last bar ~day 120
        else:
            last = dt.date.fromisoformat(bars[-1][0])
            if (dt.date.today() - last).days < 10:
                return None  # still trading, exit not reached
            j = len(bars) - 1; ended = True
    if j <= i:
        return None
    e = bars[i][4]
    if e <= 0:
        return None
    lvl = 2.0 * e if stop is None else e * (1 + stop)
    k, x, hit = j, bars[j][4], False
    for m in range(i + 1, j + 1):
        if bars[m][2] >= lvl:
            k, hit = m, True
            x = 2.0 * e if stop is None else max(bars[m][1], lvl)
            break
    g = max(-1.0, (e - x) / e)
    days = (dt.date.fromisoformat(bars[k][0]) - dt.date.fromisoformat(bars[i][0])).days
    adv = statistics.median([b[4] * b[5] for b in bars[max(0, i - 4):i + 1]] or [0])
    return {"g": g, "c": cost / 100, "days": days, "hit": hit, "ended": ended, "date": r["date"],
            "d0": bars[i][0], "d1": bars[k][0], "adv": adv, "t": r["t"]}


def conf(trs, key, it=4000, seed=1):
    """Month-block bootstrap of the mean (same method as ipo_short.boot): 90% and 95% ranges, share of resampled
    means > 0, plus a plain t-stat of the trade returns and its two-sided p (normal approximation)."""
    by = {}
    for t in trs:
        by.setdefault(t["date"][:7], []).append(t[key])
    ks = list(by); rnd = S.random.Random(seed); ms = []
    for _ in range(it):
        xs = [x for k in (rnd.choice(ks) for _ in ks) for x in by[k]]
        ms.append(statistics.mean(xs))
    ms.sort()
    q = lambda f: ms[min(it - 1, int(f * it))]
    xs = [t[key] for t in trs]
    n = len(xs); m = statistics.mean(xs); sd = statistics.stdev(xs) if n > 1 else 0.0
    tst = m / (sd / n ** 0.5) if sd > 0 else 0.0
    pv = 1 - math.erf(abs(tst) / 2 ** 0.5) if sd > 0 else 1.0
    return {"lo90": q(0.05), "hi90": q(0.95), "lo95": q(0.025), "hi95": q(0.975),
            "pgt0": sum(x > 0 for x in ms) / it, "t": tst, "p": pv}


def net(t, b):
    return max(-1.0, t["g"] - t["c"] - b / 100 * t["days"] / 365)


def lbl_stop(s):
    return "no stop" if s is None else f"stop +{s*100:.0f}%"


def book(trs, b, nav, size, adv_pct):
    evs = sorted(trs, key=lambda t: t["d0"])
    open_, pnl, taken, cut, skip = [], [], 0, 0, 0
    for t in evs:
        open_ = [o for o in open_ if o[0] > t["d0"]]
        room = nav - sum(o[1] for o in open_)
        want = min(size / 100 * nav, adv_pct / 100 * t["adv"])
        n = min(want, room)
        if n < 1000:
            skip += 1; continue
        cut += n < want; taken += 1
        open_.append((t["d1"], n))
        pnl.append((t["d1"], n * net(t, b)))
    pnl.sort()
    cum = pk = dd = 0.0
    for _, p in pnl:
        cum += p; pk = max(pk, cum); dd = min(dd, cum - pk)
    if evs:
        ys = max(0.5, (dt.date.fromisoformat(evs[-1]["d1"]) - dt.date.fromisoformat(evs[0]["d0"])).days / 365)
    else:
        ys = 1
    return cum / ys, taken, cut, skip, dd / nav


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.path.expanduser("~/ipo"))
    ap.add_argument("--min-usd", type=float, default=100, help="min deal size $M (unknown size left out)")
    ap.add_argument("--max-usd", type=float, default=0, help="deal size below this $M (0 = no cap; bucket test)")
    ap.add_argument("--cost", type=float, default=0.3)
    ap.add_argument("--size", type=float, default=10, help="% of NAV per trade")
    ap.add_argument("--adv-pct", type=float, default=2.0)
    ap.add_argument("--out", default=None)
    ap.add_argument("--entries", default="d21close,d63close", help="close entries: d3close,d5close,d10close,d21close,d63close")
    ap.add_argument("--borrows", default="0,20,50", help="borrow rows, %%/yr")
    ap.add_argument("--key-borrow", type=float, default=20, help="borrow for the half-year (2nd), year and LOYO tables")
    a = ap.parse_args()
    global ENTRIES, BORROWS, KEYB
    ENTRIES = [(e, ENTRIES_ALL[e]) for e in a.entries.split(",") if ENTRIES_ALL.get(e) is not None]
    BORROWS = [float(x) for x in a.borrows.split(",")]
    KEYB = a.key_borrow
    out = a.out or f"{a.dir}/stops.txt"
    data = load(a.dir, a.min_usd, a.max_usd)
    L = []
    P = L.append
    P(f"IPO short follow-up  deal >= ${a.min_usd:.0f}M{(' and < $%.0fM' % a.max_usd) if a.max_usd else ''}, entry {'/'.join(e for e, _ in ENTRIES)}, exit ~6 months (bar {EXIT}), "
      f"cost {a.cost}%  {S.time.strftime('%Y-%m-%d %H:%M UTC', S.time.gmtime())}")
    P(f"IPOs with bars: {len(data)}  ({data[0]['date'] if data else '-'} .. {data[-1]['date'] if data else '-'})")
    res = {}
    for en, i in ENTRIES:
        for s in STOPS:
            res[(en, s)] = [t for t in (trade(r, i, s, a.cost) for r in data) if t]
    P("\n== GRID: entry x stop x borrow (%/yr)")
    P("   confidence: 90% / 95% = month-block bootstrap range of the mean; P(mean>0) = share of bootstrap means above 0;")
    P("   t / p = plain t-stat of the trade returns, two-sided p (normal approx; trades overlap in time, so p is optimistic)")
    ns = sorted({len(v) for v in res.values()})
    P(f"   sample: {ns[0]}..{ns[-1]} trades per row vs the shortbook backtest's 239 (2-y) / 272 (4-y) trades")
    for (en, s), trs in res.items():
        for b in BORROWS:
            xs = [net(t, b) for t in trs]
            st = S.stats(xs)
            if not st:
                P(f"  {en} {lbl_stop(s)} b{b:g}%  n 0"); continue
            for t, x in zip(trs, xs):
                t["_n"] = x
            c = conf(trs, "_n")
            P(S.line(f"{en} {lbl_stop(s):<11} b{b:g}%", st, (c["lo90"], c["hi90"])) +
              f" 95% [{c['lo95']*100:+.1f},{c['hi95']*100:+.1f}] P(mean>0) {c['pgt0']*100:3.0f}% "
              f"t {c['t']:+.2f} p {c['p']:.3f}  stops {sum(t['hit'] for t in trs)} ended {sum(t['ended'] for t in trs)}")
        P("")
    for b in sorted({BORROWS[0], KEYB}):
        P(f"\n== HALF-YEARS (borrow {b:g}%/yr): mean net % (n)")
        hs = sorted({S.half(t["date"]) for trs in res.values() for t in trs})
        P("  " + f"{'':<24}" + "".join(f"{h:>13}" for h in hs))
        for (en, s), trs in res.items():
            by = {}
            for t in trs:
                by.setdefault(S.half(t["date"]), []).append(net(t, b))
            cells = "".join(f"{statistics.mean(by[h])*100:+7.1f}({len(by[h]):>3})" if h in by else f"{'-':>13}" for h in hs)
            pos = sum(statistics.mean(v) > 0 for v in by.values())
            P(f"  {en + ' ' + lbl_stop(s):<24}{cells}   {pos}/{len(by)} halves > 0")
    P(f"\n== YEARS + LEAVE-ONE-YEAR-OUT (borrow {KEYB:g}%/yr): per-year mean (n) | mean of all OTHER years")
    for (en, s), trs in res.items():
        by = {}
        for t in trs:
            by.setdefault(t["date"][:4], []).append(net(t, KEYB))
        parts, loyo = [], []
        for y in sorted(by):
            rest = [x for yy, v in by.items() if yy != y for x in v]
            m_rest = statistics.mean(rest) if rest else float("nan")
            loyo.append(m_rest)
            parts.append(f"{y} {statistics.mean(by[y])*100:+.1f}({len(by[y])})|{m_rest*100:+.1f}")
        P(f"  {en + ' ' + lbl_stop(s):<24} worst LOYO {min(loyo)*100 if loyo else float('nan'):+.1f}%   " + "  ".join(parts))
    P(f"\n== BOOK: fixed NAV, {a.size:.0f}% NAV per trade capped at {a.adv_pct}% of 5-day median $ vol, "
      f"total open notional <= 1x NAV, P&L at cover (simple, not compounded)")
    for b in BORROWS:
        P(f"  -- borrow {b:g}%/yr")
        for (en, s), trs in res.items():
            row = []
            for nav in S.NAVS:
                py, tk, cut, sk, dd = book(trs, b, nav, a.size, a.adv_pct)
                row.append(f"${nav/1e6:g}M {py/nav*100:+6.1f}%/yr dd{dd*100:+5.0f}% ({tk} tk, {cut} cut, {sk} skip)")
            P(f"  {en + ' ' + lbl_stop(s):<24} " + " | ".join(row))
    # capacity: how far NAV can grow before the ADV cap cuts per-trade size (room cap ignored here)
    P(f"\n== CAPACITY (full edge = trades sized at {a.size:.0f}% NAV, not cut by the {a.adv_pct}% ADV cap; borrow {KEYB:g}%/yr)")
    P("   adv-cut = share of trades the ADV cap cuts; fill = summed ADV-capped size / summed wanted size;")
    P("   $/yr = 1x-NAV book P&L per year (room cap on), %/yr of NAV")
    for (en, s), trs in res.items():
        if s is not None and s != 0.50:
            continue
        P(f"  {en} {lbl_stop(s)}  n {len(trs)}")
        for nav in CAP_NAVS:
            want = a.size / 100 * nav
            caps = [min(want, a.adv_pct / 100 * t["adv"]) for t in trs]
            ac = sum(c < want for c in caps)
            fill = sum(caps) / (want * len(trs)) if trs else 0
            py, tk, cut, sk, dd = book(trs, KEYB, nav, a.size, a.adv_pct)
            P(f"    ${nav/1e6:>5g}M  adv-cut {ac/max(1,len(trs))*100:5.1f}%  fill {fill*100:5.1f}%  "
              f"${py/1e6:6.2f}M/yr {py/nav*100:+6.1f}%/yr dd{dd*100:+5.0f}%")
    wk = (ENTRIES[-1][0], 0.50)
    P(f"\n== WORST 10 ({wk[0]}, stop +50%, borrow {KEYB:g}%)")
    trs = sorted(res[wk], key=lambda t: net(t, KEYB))[:10]
    for t in trs:
        P(f"  {t['t']:<6} IPO {t['date']} in {t['d0']} out {t['d1']} {net(t, KEYB)*100:+6.1f}% "
          f"{'STOP' if t['hit'] else ('ended' if t['ended'] else '')}")
    txt = "\n".join(L)
    print(txt)
    tmp = out + ".tmp"
    open(tmp, "w").write(txt + "\n"); os.replace(tmp, out)


if __name__ == "__main__":
    main()
