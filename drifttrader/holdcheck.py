"""Buy-and-hold check (12-09, Jerome: 'if we just shorted ZETA today what would have happened?').

Holds one coin short (or long) from --start until now on each venue, $--usd per venue: entry at the first 1m bar open
at/after start, exit at the latest 1m bar open, taker fee both sides (fundxv.FEES), plus every funding settlement in
between (short receives +f x notional at that time, long pays it). Also prints the worst mark-to-market point and,
with --book, the same coin's trades in a drift book (complete history incl. backfill / short-only periods).

  python3 holdcheck.py --base ZETA --start 2026-12-09T03:00 [--side short] [--usd 1000] [--book /data/drift_fade15]

Read-only, public endpoints only. Needs fundxv.py (and trader.py for --book) beside it or in research/flushfade.
"""
import argparse
import calendar
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(HERE, "..", "research", "flushfade")):
    if p not in sys.path:
        sys.path.insert(0, p)
import fundxv  # noqa: E402

SYM = {"bybit": "{b}USDT", "bitget": "{b}USDT", "binance": "{b}USDT", "gate": "{b}_USDT", "mexc": "{b}_USDT",
       "hl": "{b}", "okx": "{b}-USDT-SWAP"}


def path(A, sym, a, b):
    out, t = {}, a
    while t < b:
        rows = A.bars(sym, t, min(t + 180 * 60, b)) or []
        for r in rows:
            if a <= r[0] <= b and r[1]:
                out[r[0]] = r[1]
        t += 180 * 60
    return sorted(out.items())


def hold(v, base, a, b, side, usd):
    A = fundxv.ADAPT[v]()
    if v == "gate":
        try:
            A.universe()       # quanto multipliers
        except Exception:  # noqa: BLE001
            pass
    sym = SYM[v].format(b=base)
    px = path(A, sym, a, b)
    if len(px) < 2:
        return {"v": v, "sym": sym, "err": "no bars"}
    p0, p1 = px[0][1], px[-1][1]
    qty = usd / p0
    fee = fundxv.FEES.get(v, 0.0)
    fees = usd * fee + qty * p1 * fee
    price_pnl = side * qty * (p1 - p0)
    funding, n = 0.0, 0
    near = dict(px)
    for t, f in A.funding(sym, a) or []:
        if a < t <= b:
            mark = near.get(t - t % 60) or min(px, key=lambda x: abs(x[0] - t))[1]
            funding += -side * f * qty * mark      # f > 0: longs pay shorts
            n += 1
    worst = min(side * qty * (p - p0) for _, p in px)
    return {"v": v, "sym": sym, "t0": px[0][0], "t1": px[-1][0], "p0": p0, "p1": p1, "move_pct": (p1 / p0 - 1) * 100,
            "price": price_pnl, "funding": funding, "n_fund": n, "fees": fees, "net": price_pnl + funding - fees,
            "worst": worst}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="ZETA")
    ap.add_argument("--start", default="2026-12-09T03:00", help="UTC, YYYY-mm-ddTHH:MM")
    ap.add_argument("--side", default="short", choices=["short", "long"])
    ap.add_argument("--usd", type=float, default=1000.0)
    ap.add_argument("--venues", default="bybit,gate,mexc,bitget,hl")
    ap.add_argument("--book", default=None, help="drift book dir to compare (its trades in this coin)")
    a = ap.parse_args(argv)
    t0 = calendar.timegm(time.strptime(a.start, "%Y-%m-%dT%H:%M"))
    t1 = int(time.time())
    side = -1 if a.side == "short" else 1
    print(f"{a.side} {a.base} ${a.usd:,.0f} per venue from {a.start} UTC to {time.strftime('%Y-%m-%d %H:%M', time.gmtime(t1))} UTC")
    tot = {"price": 0.0, "funding": 0.0, "fees": 0.0, "net": 0.0}
    for v in a.venues.split(","):
        try:
            r = hold(v, a.base.upper(), t0, t1, side, a.usd)
        except Exception as e:  # noqa: BLE001
            r = {"v": v, "err": str(e)[:120]}
        if r.get("err"):
            print(f"  {v:<7} {r.get('sym', '')}: {r['err']}")
            continue
        for k in tot:
            tot[k] += r[k]
        print(f"  {v:<7} {r['sym']:<14} {r['p0']:.5g} -> {r['p1']:.5g} ({r['move_pct']:+.2f}%)  price ${r['price']:+8.2f}  "
              f"funding ${r['funding']:+7.2f} ({r['n_fund']} settl)  fees ${r['fees']:.2f}  NET ${r['net']:+8.2f}  "
              f"worst mark ${r['worst']:+.2f}")
    print(f"  ALL     price ${tot['price']:+.2f}  funding ${tot['funding']:+.2f}  fees ${tot['fees']:.2f}  NET ${tot['net']:+.2f}")
    if a.book:
        import trader
        rows, periods = trader.load_history(a.book)
        cl = [r for r in trader.with_paid(rows) if str(r.get("sym", "")).upper().replace("_", "").replace("-", "")
              .startswith(a.base.upper()) and r.get("t", 0) >= t0]
        print(f"{a.book}: {len(cl)} {a.base} trades since {a.start}, net ${sum(r.get('net') or 0 for r in cl):+,.2f}")
        for p in periods or [None]:
            rs = [r for r in cl if r.get("period") == p]
            if p and rs:
                print(f"  {p:<17} n {len(rs):>3}  net ${sum(r.get('net') or 0 for r in rs):+,.2f}")


if __name__ == "__main__":
    main()
