"""Sharpe / Sortino / max DD of the IPO short book on DAILY mark-to-market equity, at leverage 1x / 1.5x / 2x
(12-15, Jerome: 'give me the sharpe ratio for the strategy as it currently sits' + 'then run leverage at 1.5 and 2').

Rule (current lead): non-SPAC deals >= --min-usd ($M, 500), short at the close of bar --entry-bar (62 = day 63),
cover at the 6-month exit (ipo_stops.trade: bar 125, capped file's last bar, delisted = last close), no stop
(a high >= 2x entry = -100% of the notional), 0.3% round trip at entry, borrow --borrow %/yr accrued daily.
Book: fixed NAV (not compounded), per trade min(--size % x L x NAV, --adv-pct % of 5-day median $ vol), total open
notional <= L x NAV, skip < $1k. Every trade is marked at each bar close; daily return = change in book P&L / NAV
on the union of all trading days from first entry to last exit (idle days count as 0).
Sharpe = (252 x mean daily - rf) / (sqrt(252) x sd daily); Sortino uses the downside deviation (days < 0 vs 0);
monthly Sharpe (month-end equity, x sqrt 12) printed too, the shortbook deck's method (1.65 gross / 1.2 net, rf 4%).
Reads saved bars only (DIR/bars); writes DIR/sharpe.txt (atomic). Stdlib.
"""
import argparse, bisect, datetime as dt, math, os, statistics, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ipo_stops as T  # noqa: E402


def paths(rows, i, cost):
    out = []
    for r in rows:
        t = T.trade(r, i, None, cost)
        if not t:
            continue
        b = r["bars"]
        k = next(m for m in range(i, len(b)) if b[m][0] == t["d1"])
        e = b[i][4]
        marks = []  # (date, gross short return at that close), liquidation pinned at -1
        for m in range(i + 1, k + 1):
            g = -1.0 if (t["hit"] and m == k) else (e - b[m][4]) / e
            marks.append((b[m][0], max(-1.0, g)))
        t["marks"] = marks
        out.append(t)
    return out


def run(trs, days, nav, lev, size, adv_pct, borrow, cost):
    d0 = dt.date.fromisoformat
    open_, taken, cut, advc = [], [], 0, 0
    for t in sorted(trs, key=lambda t: t["d0"]):
        open_ = [o for o in open_ if o[0] > t["d0"]]
        room = lev * nav - sum(o[1] for o in open_)
        want = min(size / 100 * lev * nav, adv_pct / 100 * t["adv"])
        n = min(want, room)
        if n < 1000:
            continue
        cut += n < want; advc += want < size / 100 * lev * nav
        open_.append((t["d1"], n)); taken.append((t, n))
    pnl = [0.0] * len(days)  # cumulative book P&L at each day's close
    for t, n in taken:
        a = bisect.bisect_left(days, t["d0"])
        pnl_t = [-n * cost / 100]  # cost booked on the entry day
        mk = dict(t["marks"]); last = 0.0
        for j in range(a + 1, len(days)):
            if days[j] > t["d1"]:
                break
            last = mk.get(days[j], last)
            bor = borrow / 100 * (d0(days[j]) - d0(t["d0"])).days / 365
            pnl_t.append(n * max(-1.0, last - bor - cost / 100))  # loss capped at the notional, as ipo_stops.net
        fin = pnl_t[-1]
        for j in range(len(pnl_t)):
            pnl[a + j] += pnl_t[j]
        for j in range(a + len(pnl_t), len(days)):
            pnl[j] += fin
    rets = [(pnl[j] - (pnl[j - 1] if j else 0.0)) / nav for j in range(len(days))]
    eq = [nav + p for p in pnl]
    pk, dd = eq[0], 0.0
    for x in eq:
        pk = max(pk, x); dd = min(dd, x / pk - 1)
    yrs = max(0.5, (d0(days[-1]) - d0(days[0])).days / 365.25)
    m, sd = statistics.mean(rets), statistics.pstdev(rets)
    dn = math.sqrt(sum(min(0.0, r) ** 2 for r in rets) / len(rets))
    ann = 252 * m
    me = {}
    for d, x in zip(days, eq):
        me[d[:7]] = x
    mv = list(me.values()); mr = [(mv[i] - mv[i - 1]) / nav for i in range(1, len(mv))]
    msd = statistics.pstdev(mr) if len(mr) > 1 else 0
    f = lambda rf: (ann - rf) / (sd * math.sqrt(252)) if sd else float("nan")
    fm = lambda rf: (statistics.mean(mr) * 12 - rf) / (msd * math.sqrt(12)) if msd else float("nan")
    chk = sum(n * T.net(t, borrow) for t, n in taken)  # same trades priced at cover = final book P&L
    if abs(chk - pnl[-1]) > 1e-6 * nav + 1:
        print(f"  WARN NAV ${nav/1e6:g}M {lev:g}x: daily marks end at ${pnl[-1]:,.0f} vs trades at cover ${chk:,.0f}", flush=True)
    return {"n": len(taken), "cut": cut, "advc": advc, "pct_yr": pnl[-1] / nav / yrs * 100, "usd_yr": pnl[-1] / yrs,
            "sh0": f(0), "sh4": f(0.04), "so0": ann / (dn * math.sqrt(252)) if dn else float("nan"),
            "so4": (ann - 0.04) / (dn * math.sqrt(252)) if dn else float("nan"), "dd": dd * 100,
            "msh0": fm(0), "msh4": fm(0.04), "vol": sd * math.sqrt(252) * 100, "yrs": yrs,
            "peak_open": max(sum(n for t, n in taken if t["d0"] <= d < t["d1"]) for d in days) / nav}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", default=os.path.expanduser("~/ipo"))
    ap.add_argument("--min-usd", type=float, default=500)
    ap.add_argument("--entry-bar", type=int, default=62)
    ap.add_argument("--borrow", type=float, default=5)
    ap.add_argument("--cost", type=float, default=0.3)
    ap.add_argument("--size", type=float, default=10)
    ap.add_argument("--adv-pct", type=float, default=2.0)
    ap.add_argument("--navs", default="1e6,3e6,10e6")
    ap.add_argument("--levs", default="1,1.5,2")
    a = ap.parse_args()
    rows = T.load(a.dir, a.min_usd)
    trs = paths(rows, a.entry_bar, a.cost)
    if not trs:
        print("no trades"); return
    lo, hi = min(t["d0"] for t in trs), max(t["d1"] for t in trs)
    days = sorted({b[0] for r in rows for b in r["bars"] if lo <= b[0] <= hi})
    L = [f"IPO SHORT BOOK, daily mark-to-market: deal >= ${a.min_usd:g}M, short bar {a.entry_bar} close, 6m exit, no stop, "
         f"borrow {a.borrow:g}%/yr, cost {a.cost}%, {a.size:g}% x L of NAV per trade (<= {a.adv_pct}% ADV), open <= L x NAV, "
         f"fixed NAV (simple)", f"trades {len(trs)}, {lo} .. {hi}, {len(days)} trading days",
         "   NAV   lev   tk  adv-cut room-cut   %/yr      $/yr    vol  Sharpe rf0/rf4  Sortino rf0/rf4  maxDD  monthly Sharpe rf0/rf4  peak open"]
    for nav in (float(x) for x in a.navs.split(",")):
        for lev in (float(x) for x in a.levs.split(",")):
            s = run(trs, days, nav, lev, a.size, a.adv_pct, a.borrow, a.cost)
            L.append(f"  ${nav/1e6:>4g}M {lev:>4g}x {s['n']:>4} {s['advc']:>7} {s['cut']:>8} {s['pct_yr']:+6.1f}% ${s['usd_yr']/1e6:6.2f}M "
                     f"{s['vol']:5.1f}%   {s['sh0']:5.2f} / {s['sh4']:5.2f}    {s['so0']:5.2f} / {s['so4']:5.2f}  {s['dd']:+5.0f}%"
                     f"        {s['msh0']:5.2f} / {s['msh4']:5.2f}       {s['peak_open']:.2f}x")
    txt = "\n".join(L); print(txt)
    out = f"{a.dir}/sharpe.txt"; tmp = out + ".tmp"
    open(tmp, "w").write(txt + "\n"); os.replace(tmp, out)


if __name__ == "__main__":
    main()
