"""Step 2c: what does it cost to HOLD the spot inventory the premium trades sell from? (12-08, Jerome)

verify.py --pairs bybit_perp/binance_spot --hedge bybit_perp found the trades make ~$218/d on tapes, but a standing
Bybit short hedge on the inventory paid ~$333/d of negative funding over the 14 days (the spot premium and the deep
negative funding are the same crowding). This prints, per base traded in that pair set, at the base's max size cap:

  A  full hedge on Bybit perp (what verify charged)
  B  full hedge on each other perp venue we have bars for (Binance/OKX/Bitget/Gate), cheapest flagged (hindsight)
  C  no hedge: spot price P&L over the window (first to last close) and the worst drawdown on the way
  D  part-time Bybit hedge: after each settlement, keep the short only while the trailing 24 h settled sum is
     above -T (cheap); otherwise drop it and carry the spot move until the next settlement; T = 0.5/1/2 %
  plus the trades' bar $/d (tape was ~0.8x bar in verify_bb) so each row can be read as trades + carry.

Usage (helper, after study.py --save-trades):
    python inventory.py --dir /tmp/br --trades /tmp/br/trades.jsonl.gz [--pair bybit_perp/binance_spot] [--drop ONDO]
"""
from __future__ import annotations

import argparse
import gzip
import json
import os

COLS = ["kind", "ci", "half", "net", "gain", "fund", "cap", "hold", "z", "fal", "qmin", "newf", "name", "needs", "e", "xi"]
PERPS = ["bybit_perp", "binance_perp", "okx_perp", "bitget_perp", "gate_perp"]


def load_bars(d, m):
    try:
        with gzip.open(os.path.join(d, "bars", m["m"], m["s"].replace("/", "_") + ".json.gz"), "rt") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def close_at(c, i):
    for j in range(min(i, len(c) - 1), max(i - 120, -1), -1):
        if j >= 0 and c[j]:
            return c[j]
    return None


def part_time(fund, c, t0, t1, thr):
    """Return (funding paid as a fraction, spot return carried unhedged, share of settlements hedged)."""
    fu = sorted((t, r) for t, r in fund if t <= t1)
    pay = carry = 0.0
    hedged, n_on, n = True, 0, 0
    prev_t = t0
    for t, r in fu:
        if t <= t0:
            continue
        if hedged:
            pay += r
            n_on += 1
        else:
            a, b = close_at(c, int((prev_t - t0) // 60)), close_at(c, int((t - t0) // 60))
            if a and b:
                carry += b / a - 1
        n += 1
        trail = sum(x for tt, x in fu if t - 86400 < tt <= t)
        hedged = trail > -thr
        prev_t = t
    if not hedged:
        a, b = close_at(c, int((prev_t - t0) // 60)), close_at(c, int((t1 - t0) // 60) - 1)
        if a and b:
            carry += b / a - 1
    return pay, carry, (n_on / n if n else 0.0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="/tmp/br")
    ap.add_argument("--trades", default="/tmp/br/trades.jsonl.gz")
    ap.add_argument("--pair", default="bybit_perp/binance_spot")
    ap.add_argument("--kinds", default="PS-same,PS-x")
    ap.add_argument("--drop", default="ONDO")
    ap.add_argument("--thr", default="0.005,0.01,0.02")
    a = ap.parse_args()

    uni = json.load(open(os.path.join(a.dir, "universe.json")))
    t0, t1 = uni["t0"], uni["t1"]
    days = (t1 - t0) / 86400
    mk = {(m["m"], m["base"]): m for m in uni["markets"]}
    perp_m, spot_m = a.pair.split("/")
    drop, kinds = {x.upper() for x in a.drop.split(",") if x}, set(a.kinds.split(","))
    size, bar_usd = {}, {}
    with gzip.open(a.trades, "rt") as fh:
        for line in fh:
            r = dict(zip(COLS, json.loads(line)))
            base, pair = r["name"].split(" ", 1)
            if r["kind"] in kinds and pair == a.pair and base not in drop:
                size[base] = max(size.get(base, 0), r["cap"])
                bar_usd[base] = bar_usd.get(base, 0) + r["net"] * r["cap"] / days
    thrs = [float(x) for x in a.thr.split(",")]
    print(f"basisrev inventory | pair {a.pair} | {len(size)} bases | window {days:.1f} d | $ per day at each base's max cap")
    print("  base       size | trades(bar) | A bybit hedge | B best other venue       | C unhedged (dd)     | "
          + " | ".join(f"D T{t * 100:g}% (on%)" for t in thrs))
    tot = {"tr": 0.0, "A": 0.0, "B": 0.0, "C": 0.0, **{t: 0.0 for t in thrs}}
    for b in sorted(size, key=lambda x: -bar_usd[x]):
        s = size[b]
        sp = mk.get((spot_m, b))
        sb = load_bars(a.dir, sp) if sp else None
        c = (sb or {}).get("c") or []
        hed = {}
        for pm in PERPS:
            m = mk.get((pm, b))
            pb = load_bars(a.dir, m) if m else None
            if pb and pb.get("fund"):
                hed[pm] = (sum(r for t, r in pb["fund"] if t0 < t <= t1), pb["fund"])
        A = hed[perp_m][0] * s / days if perp_m in hed else None
        others = {k: v[0] * s / days for k, v in hed.items() if k != perp_m}
        bk = max(others, key=others.get) if others else None
        first = next((x for x in c if x), None)
        last = next((x for x in reversed(c) if x), None)
        C = dd = None
        if first and last:
            C = (last / first - 1) * s / days
            peak, mdd = first, 0.0
            for x in c:
                if x:
                    peak = max(peak, x)
                    mdd = min(mdd, x / peak - 1)
            dd = mdd * s
        D = {}
        if perp_m in hed and c:
            for t in thrs:
                pay, carry, on = part_time(hed[perp_m][1], c, t0, t1, t)
                D[t] = ((pay + carry) * s / days, on)
        tot["tr"] += bar_usd[b]
        for k, v in (("A", A), ("B", others.get(bk) if bk else None), ("C", C)):
            tot[k] += v or 0.0
        for t in thrs:
            tot[t] += D.get(t, (0.0, 0))[0]
        f = lambda v: f"{v:+8.1f}" if v is not None else "     n/a"  # noqa: E731
        btxt = f"{f(others[bk])} {bk:13s}" if bk else f"{'n/a':>22s}"
        ctxt = f"{f(C)} ({dd:+7,.0f})" if dd is not None else f"{f(C)} (    n/a)"
        print(f"  {b:8s} {s:7,.0f} | {bar_usd[b]:+9.1f}   | {f(A)}      | {btxt}  | {ctxt}")
        print("      " + " | ".join(f"D T{t * 100:g}%: {f(D[t][0])} ({D[t][1] * 100:3.0f}%)" if t in D else f"D T{t * 100:g}%: n/a"
                                    for t in thrs))
    print(f"\n  TOTAL trades(bar) ${tot['tr']:+,.0f}/d (tape ~0.8x) | carry: A bybit hedge ${tot['A']:+,.0f}/d | "
          f"B best other venue ${tot['B']:+,.0f}/d (hindsight pick per base) | C unhedged ${tot['C']:+,.0f}/d | "
          + " | ".join(f"D T{t * 100:g}% ${tot[t]:+,.0f}/d" for t in thrs))
    print("  read: trades + carry = net $/d; C and D carry the coins' own price moves over 14 days (one sample, not an edge)")
    print("\nDONE")


if __name__ == "__main__":
    main()
