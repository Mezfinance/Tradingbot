"""Blow-up risk of the funding-drift FADE book at 1x / 2x / 3x (12-14, Jerome: 'I'm assuming we'll find that the
chance of blowing up the book will be quite high').

Replays the live book's rule and sizing on (A) the 90 d backtest (fundxv xv_*.json, 1m bar opens) and (B) the live
recorder (fundlive live.jsonl: real book reads + 1m bar opens to +61 m), reported separately:
  * SHORT fade after negative funding (`--side both` adds the long fade), enter T (+1 s), close T + 15 min
  * bar |f| >= 0.5% (4 h+ coins); group 'all intervals' adds 1 h / 2 h coins at the data floor 0.5% (the 0.3% hourly
    band can't be tested: the backtest and the recorder only keep |f| >= 0.5%)
  * one account per venue (start equity split evenly across --venues), same-settlement entries on a venue split
    free margin x 0.9 x lev EVENLY (trader.split_sizes), each capped at $5k and at book depth, skip under $200
  * isolated margin per trade: the loss of one trade never exceeds its margin (liquidation ~1/lev - 0.5%)
  * 8% stop on the price path: exits at the first path price past the stop, AT that price (a gap fills past the
    stop). Path = 1m bar opens (backtest) / book mids at +2..+300 s then 1m bar opens (recorder), plus 1m highs/lows
    when a `fundiv rules` hi/lo cache is given (--hilo). Opens miss wicks, so real stop-outs come more often.
  * fees + spread + impact (backtest: fundxv cost model; recorder: VWAP at the trade's size + taker fee x2)
  * 10% day halt as built: closed P&L only, blocks NEW entries for the rest of the UTC day, never closes positions
  * compounding from --start (default $1,500)
Risk: actual-order max drawdown, worst settlement batch (% of book equity), then --boot runs of RESHUFFLED batch order
(same batches, random order) and BOOTSTRAP (batches drawn with replacement) over --horizon-d days: chance of a 50%+
drawdown, of RUIN (book equity <= --ruin x start at any point), of ending below start, and the final-equity spread.

  python fadeblow.py --xv-dir /tmp/fx > /tmp/fx/blow_hist.txt          # history (fundrift)
  python fadeblow.py --live /tmp/fl/live.jsonl > /tmp/fx/blow_rec.txt   # recorder (fundrift: has live.jsonl)
Read-only (the recorder part reads the venues' public funding history for the interval). Stdlib. Result file only.
"""
import argparse
import os
import random
import statistics as stt
import sys
import time
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, "/data/drift", "/tmp/fl", "/tmp/fx"):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.append(p)
import fundiv  # noqa: E402
import fundxv  # noqa: E402

MM = 0.005          # maintenance margin: isolated liquidation at ~1/lev - MM adverse


def path_exit(path, entry, o, stop, slip):
    """path = [(t, hi, lo)] in time order; o = +1 long / -1 short. -> exit price if the stop is touched, else None.
    Fill = the stop level - slip, or the touching price itself if it already gapped past the level."""
    if stop <= 0:
        return None
    lvl = entry * (1 - o * stop / 100)
    for _, hi, lo in path:
        adverse = hi if o < 0 else lo
        if (o < 0 and adverse >= lvl) or (o > 0 and adverse <= lvl):
            if hi == lo:                                   # a single print (open / mid): fill AT it (gap past)
                px = adverse
            else:                                          # a wick touched it: fill at the level
                px = lvl
            return px * (1 - o * slip)
    return None


def cap_liq(net, lev):
    """isolated: a trade can lose at most its margin (= notional / lev)."""
    return max(net, -(1.0 / lev - MM)) if lev > 1 else max(net, -1.0)


# ---------------------------------------------------------------- events
def xv_events(a, hilo):
    sys.path.insert(0, a.xv_dir)
    import flush
    vs_ok = set(a.venues.split(","))
    na = SimpleNamespace(dir=a.xv_dir, venues=",".join(v for v in fundxv.VENUES if v in vs_ok), thr=a.thr, cap=a.cap,
                         turn_cap=0.02)
    evs, _ = fundxv.load(na)
    import json
    fund = {}
    for v in vs_ok:
        pth = os.path.join(a.xv_dir, f"xv_{v}.json")
        if os.path.exists(pth):
            fund[v] = {k: sorted((int(t), f) for t, f in rr) for k, rr in json.load(open(pth))["funding"].items()}
    h = max(1, a.exit // 60)
    out = []
    for e in evs:
        o = 1 if e["f"] > 0 else -1                        # fade: short after negative funding
        if (o < 0 and "short" not in a.sides) or (o > 0 and "long" not in a.sides):
            continue
        p0, p1 = e["p"].get(e["T"]), e["p"].get(e["T"] + h * 60)
        if not (p0 and p1) or e["turn60"] <= 0:
            continue
        path = [(e["T"] + i * 60, e["p"][e["T"] + i * 60], e["p"][e["T"] + i * 60]) for i in range(1, h + 1)
                if e["p"].get(e["T"] + i * 60)]
        hl = hilo.get(f"{e['v']}|{e['sym']}|{e['T']}") if hilo else None
        if hl:
            path = sorted(path + [(int(t) + 59, x[0], x[1]) for t, x in hl.items() if int(t) < e["T"] + a.exit])
        iv = fundiv.interval_at(fund.get(e["v"], {}).get(e["sym"], []), e["T"])
        ca = SimpleNamespace(fee=fundxv.FEES[e["v"]], min_half_spread=0.0003, book_mult=1.0, turn_cap=0.02)
        sx = path_exit(path, p0, o, a.stop, a.slip)
        gross = o * ((sx or p1) / p0 - 1)

        def price(z, lev, g=gross, t60=e["turn60"], c=ca):
            return cap_liq(g - 2 * flush.cost_side(z, t60, None, c), lev)
        out.append({"T": e["T"], "v": e["v"], "base": e["base"], "absf": abs(e["f"]) * 100, "iv": iv,
                    "depth": 0.02 * e["turn60"], "price": price, "stopped": sx is not None, "gross": gross})
    return out


def rec_events(a, hilo):
    import fundlive
    snaps, done = fundlive.load(a.live)
    vs_ok = set(a.venues.split(","))
    iv = fundiv.Intervals()
    out = []
    for e in sorted(done.values(), key=lambda e: e["T"]):
        if e["v"] not in vs_ok:
            continue
        f = e["f_paid"] if e.get("f_paid") is not None else e["f_pred"]
        o = 1 if f > 0 else -1
        if abs(f) * 100 < a.thr or (o < 0 and "short" not in a.sides) or (o > 0 and "long" not in a.sides):
            continue
        S = snaps.get(e["id"], {})
        S1, SX = S.get(1), S.get(a.exit)
        if not (S1 and SX and S1.get("bid") and S1.get("ask")):
            continue
        op = {int(t): x for t, x in (e.get("bars") or [])}
        path = [(e["T"] + x, (S[x]["bid"] + S[x]["ask"]) / 2, (S[x]["bid"] + S[x]["ask"]) / 2)
                for x in (2, 5, 10, 30, 60, 120, 300) if x < a.exit and S.get(x) and S[x].get("bid") and S[x].get("ask")]
        path += [(t, x, x) for t, x in op.items() if e["T"] + 60 <= t < e["T"] + a.exit]
        hl = hilo.get(f"{e['v']}|{e['sym']}|{e['T']}") if hilo else None
        if hl:
            path += [(int(t) + 59, x[0], x[1]) for t, x in hl.items() if e["T"] + 60 <= int(t) < e["T"] + a.exit]
        path.sort()
        fee = fundiv.coin_fee_rec(e["v"])
        dep = fundiv._depth_rec(S1, o, (S1["bid"] + S1["ask"]) / 2, a.slip_cap)
        mid1 = (S1["bid"] + S1["ask"]) / 2
        sx_mid = path_exit(path, mid1, o, a.stop, a.slip)

        def price(z, lev, S1=S1, SX=SX, o=o, fee=fee, sx=sx_mid, mid1=mid1):
            pi = fundiv.interp_px(S1, o, z)
            if not pi:
                return None
            if sx is not None:                             # stop: the path move from mid, applied to our fill
                po = pi * (sx / mid1)
            else:
                po = fundiv.interp_px(SX, -o, z)
                if not po:
                    return None
            return cap_liq(o * (po / pi - 1) - 2 * fee, lev)
        out.append({"T": e["T"], "v": e["v"], "base": e["base"], "absf": abs(f) * 100,
                    "iv": iv.get(e["v"], e["sym"], e["T"]), "depth": dep, "price": price, "stopped": sx_mid is not None,
                    "gross": None})
    return out


# ---------------------------------------------------------------- the book
def simulate(batches, a, lev, keep=False):
    """batches = [(T, [events])] in time order -> dict. One account per venue (start split evenly)."""
    vs = a.venues.split(",")
    eqv = {v: a.start / len(vs) for v in vs}
    book = lambda: sum(eqv.values())
    peak, dd, opn = a.start, 0.0, []
    day, day0, day_pnl, halted = None, a.start, 0.0, set()
    n = stops = liqs = 0
    worst = (0.0, None, None)
    ruined, low = False, a.start
    trades = []

    def settle(upto):
        nonlocal peak, dd, day_pnl, low, opn
        for o in sorted([o for o in opn if o[0] <= upto]):
            eqv[o[1]] += o[3]
            day_pnl += o[3]
            b = book()
            peak = max(peak, b)
            low = min(low, b)
            dd = min(dd, b / peak - 1)
        opn = [o for o in opn if o[0] > upto]

    for T, evs in batches:
        settle(T)
        if book() <= a.ruin * a.start:
            ruined = True
            break
        d = time.strftime("%Y-%m-%d", time.gmtime(T))
        if d != day:
            day, day0, day_pnl = d, book(), 0.0
        if day_pnl <= -a.halt * day0:
            halted.add(d)
            continue
        b0, bp, who = book(), 0.0, []
        for v in vs:
            sig = sorted([e for e in evs if e["v"] == v], key=lambda e: -e["absf"])
            if not sig:
                continue
            free = eqv[v] - sum(o[2] for o in opn if o[1] == v)
            caps = [min(a.cap, e["depth"]) for e in sig]
            sizes = fundiv._wsplit(caps, [1.0] * len(sig), free * a.use * lev, a.min_n)
            for e, z in zip(sig, sizes):
                if z < a.min_n:
                    continue
                net = e["price"](z, lev)
                if net is None:
                    continue
                n += 1
                stops += e["stopped"]
                liqs += net <= -(1.0 / lev - MM) + 1e-9 and lev > 1
                opn.append((T + a.exit, v, z / lev, z * net))
                bp += z * net
                who.append(f"{e['base']}@{v[:2]} {net * 100:+.0f}%")
                if keep:
                    trades.append((T, net, z))
        if b0 > 0 and bp / b0 < worst[0]:
            worst = (bp / b0, T, who)
    settle(float("inf"))
    return {"final": book(), "dd": dd, "n": n, "stops": stops, "liqs": liqs, "halts": len(halted), "worst": worst,
            "ruined": ruined or book() <= a.ruin * a.start, "low": low, "trades": trades}


def group_batches(evs):
    by = {}
    for e in evs:
        by.setdefault(e["T"], []).append(e)
    return sorted(by.items())


def timeline(Ts, horizon_s):
    """original settlement times, tiled (shifted by the span) until the horizon is covered."""
    if not Ts:
        return []
    span = max(Ts[-1] - Ts[0], 3600) + 3600
    out, k = [], 0
    while True:
        for t in Ts:
            x = t + k * span
            if x - Ts[0] > horizon_s:
                return out
            out.append(x)
        k += 1


def resample(batches, line, mode, rng):
    """reshuffle = the real batches in a random order (tiled when the horizon is longer); boot = drawn with
    replacement. Batch contents keep their own events; only their time slot moves."""
    contents = [b for _, b in batches]
    if mode == "shuffle":
        pool = []
        while len(pool) < len(line):
            c = contents[:]
            rng.shuffle(c)
            pool += c
    else:
        pool = [rng.choice(contents) for _ in line]
    return list(zip(line, pool[:len(line)]))


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, max(0, int(q * (len(xs) - 1) + 0.5)))]


def report(evs, a, title):
    if not evs:
        print(f"\n##### {title}: no events")
        return
    groups = [("4 h+ coins (|f| >= 0.5%)", lambda e: (e["iv"] or 0) >= 4),
              ("ALL intervals (1 h / 2 h coins at the 0.5% data floor too)", lambda e: True)]
    for gname, gok in groups:
        G = [e for e in evs if gok(e)]
        B = group_batches(G)
        if not B:
            print(f"\n  === {title}: {gname}: none")
            continue
        t0, t1 = B[0][0], B[-1][0]
        days = max((t1 - t0) / 86400, 1 / 24)
        nst = sum(e["stopped"] for e in G)
        print(f"\n  ========== {title}: {gname} ==========")
        print(f"  {len(G)} signals in {len(B)} settlement batches over {days:.1f} d "
              f"({time.strftime('%m-%d', time.gmtime(t0))} .. {time.strftime('%m-%d', time.gmtime(t1))}), "
              f"{len(G) / days:.1f}/day, stop {a.stop:g}% touched on {nst} ({nst / len(G) * 100:.1f}%), "
              f"biggest batch {max(len(b) for _, b in B)} signals")
        print(f"  ACTUAL ORDER, start ${a.start:,.0f} split over {a.venues}:")
        print(f"    {'lev':>4} {'trades':>6} {'mean':>7} {'final $':>9} {'return':>8} {'maxDD':>7} {'low $':>8} "
              f"{'halts':>5} {'stops':>5} {'liqs':>4}  worst batch (% of book)")
        for lev in a.levs:
            r = simulate(B, a, lev, keep=True)
            mean = stt.mean(n for _, n, _ in r["trades"]) * 100 if r["trades"] else 0.0
            w = r["worst"]
            wtxt = (f"{w[0] * 100:+.1f}% {time.strftime('%m-%d %H:%M', time.gmtime(w[1]))} {', '.join(w[2][:5])}"
                    if w[1] else "n/a")
            print(f"    {lev:>3g}x {r['n']:6d} {mean:+6.2f}% {r['final']:9,.0f} {(r['final'] / a.start - 1) * 100:+7.0f}% "
                  f"{r['dd'] * 100:6.1f}% {r['low']:8,.0f} {r['halts']:5d} {r['stops']:5d} {r['liqs']:4d}  {wtxt}"
                  + ("  RUINED" if r["ruined"] else ""))
        line = timeline([t for t, _ in B], a.horizon_d * 86400)
        print(f"  RESAMPLED x{a.boot} over {a.horizon_d:g} d ({len(line)} batch slots; real order and day boundaries "
              f"of the original timeline, tiled if shorter). Ruin = book <= {a.ruin * 100:.0f}% of start at any point.")
        print(f"    {'mode':<8} {'lev':>4} {'P(DD<=-50%)':>11} {'P(ruin)':>8} {'P(<start)':>9} {'med DD':>7} "
              f"{'5% DD':>7} {'med final':>10} {'5% final':>9} {'95% final':>10} {'worst batch 5%':>14}")
        for mode in ("shuffle", "boot"):
            for lev in a.levs:
                rng = random.Random(a.seed + int(lev * 10) + (0 if mode == "shuffle" else 1000))
                R = [simulate(resample(B, line, mode, rng), a, lev) for _ in range(a.boot)]
                dds = [r["dd"] for r in R]
                fin = [r["final"] for r in R]
                print(f"    {mode:<8} {lev:>3g}x {sum(d <= -0.5 for d in dds) / len(R) * 100:10.1f}% "
                      f"{sum(r['ruined'] for r in R) / len(R) * 100:7.1f}% "
                      f"{sum(f < a.start for f in fin) / len(R) * 100:8.1f}% {stt.median(dds) * 100:6.1f}% "
                      f"{pct(dds, 0.05) * 100:6.1f}% {stt.median(fin):10,.0f} {pct(fin, 0.05):9,.0f} "
                      f"{pct(fin, 0.95):10,.0f} {pct([r['worst'][0] for r in R], 0.05) * 100:13.1f}%")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--xv-dir", default="")
    ap.add_argument("--live", default="")
    ap.add_argument("--hilo", default="", help="fundiv rules hi/lo cache json (1m highs/lows), optional")
    ap.add_argument("--venues", default="bitget,bybit")
    ap.add_argument("--side", default="short", choices=["short", "both"])
    ap.add_argument("--thr", type=float, default=0.5)
    ap.add_argument("--exit", type=int, default=900)
    ap.add_argument("--stop", type=float, default=8.0)
    ap.add_argument("--slip", type=float, default=0.001, help="extra slip on a stop fill (fraction)")
    ap.add_argument("--slip-cap", type=float, default=0.25, help="recorder depth cap: entry walk <= this %% of mid")
    ap.add_argument("--cap", type=float, default=5000)
    ap.add_argument("--use", type=float, default=0.9)
    ap.add_argument("--min-n", type=float, default=200)
    ap.add_argument("--halt", type=float, default=0.10)
    ap.add_argument("--start", type=float, default=1500)
    ap.add_argument("--levs", type=lambda x: [float(v) for v in x.split(",")], default=[1, 2, 3])
    ap.add_argument("--boot", type=int, default=1000)
    ap.add_argument("--horizon-d", type=float, default=90)
    ap.add_argument("--ruin", type=float, default=0.10)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args(argv)
    a.sides = ("short", "long") if a.side == "both" else ("short",)
    hilo = {}
    if a.hilo and os.path.exists(a.hilo):
        import json
        hilo = json.load(open(a.hilo))
    print(f"##### FADE BOOK BLOW-UP RISK: {'/'.join(a.sides)} fade, T(+1 s) -> +{a.exit // 60} min, |f| >= {a.thr:g}%, "
          f"{a.venues} (one account each), free x {a.use:g} x lev split evenly, cap ${a.cap:,.0f}, min ${a.min_n:,.0f}, "
          f"{a.stop:g}% stop on the path (gaps fill past it), isolated (loss <= margin), {a.halt * 100:.0f}% day halt on "
          f"closed P&L (blocks new entries only), compounding from ${a.start:,.0f}. hi/lo cache: "
          f"{len(hilo)} settlements" + ("" if hilo else " (none: stops on opens/mids only, wicks unseen)"))
    if a.xv_dir:
        print("\n##### (A) HISTORY 90 d backtest: entry at the T bar open (optimistic ~0.7-1 pt/trade vs real books), "
              "cost = fee + spread + sqrt impact, depth cap 2% of the last hour's turnover")
        report(xv_events(a, hilo), a, "HISTORY")
    if a.live:
        print("\n##### (B) LIVE RECORDER: real book VWAP at +1 s and +exit at the trade's size, depth cap = entry walk "
              f"<= {a.slip_cap:g}% of mid; stop path = book mids +2..+300 s then 1m bar opens")
        report(rec_events(a, hilo), a, "RECORDER")
    print("\n  Read: 'worst batch' = one settlement's summed P&L as % of the book (every venue's entries at that T). "
          "Leverage scales each batch's notional, so a batch of squeezes that gap past the stop hits 3x as hard at 3x. "
          "Resampling keeps each batch's own coins together (correlated squeezes stay correlated).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
