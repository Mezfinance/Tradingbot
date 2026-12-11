"""Fade results by the coin's FUNDING INTERVAL (1 h / 2 h / 4 h / 8 h) and hold (12-10, Jerome: IOTX (1 h coin) does
badly, KAT (4 h coin) did well; do 4 h coins beat 1 h ones, or is there a better hold for 1 h coins?).

The interval of a settlement = time since the coin's previous settlement on that venue (the interval in force at that
settlement: Bitget moved IOTX 8 h -> 1 h on 12-09, so one coin can sit in two buckets).

  python fundiv.py xv    --dir /tmp/fx            # 90 d backtest: fundxv xv_*.json (1m bar opens), needs flush.py there
  python fundiv.py rec   --live /tmp/fl/live.jsonl  # live recorder: real book reads (+1 s .. +1 h) + 1m bars to +61 m
  python fundiv.py books --dirs /data/drift_fade1,/data/drift_fade2,/data/drift_fade15,/data/drift_live
                                                   # the drift books' own closed trades, tagged by interval
  python fundiv.py sides --live /tmp/fl/live.jsonl | --dirs /data/drift_fade15 | --xv-dir /tmp/fx
                                                   # 12-10 fade longs vs shorts, 4 h / 8 h (xv = 90 d bars, optimistic)
  python fundiv.py size  --live /tmp/fl/live.jsonl  # 12-10 size sweep: FADE +1 s -> +15 m VWAP $500..$30k, >= 4 h vs all
Read-only everywhere (rec/books only call the venues' public funding-history endpoints). Stdlib.
FADE = enter against the funding receiver at T (+1 s), close after the hold; |f| >= --thr; net of taker fees
(xv also spread/impact from fundxv's cost model at --cap). Splits: n, mean, median, win %, halves, without top-3 coins.
"""
import argparse
import json
import os
import statistics as stt
import sys
import time
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(HERE, "..", "..", "research", "flushfade"), "/data/drift", "/tmp/fl", "/tmp/fx"):
    if os.path.isdir(p) and p not in sys.path:
        sys.path.append(p)
import fundxv  # noqa: E402

BUCKETS = (1, 2, 4, 8)
HOLDS_M = [1, 2, 5, 10, 15, 20, 30, 45, 60]


def bucket(gap_s):
    """Seconds since the previous settlement -> 1/2/4/8 (hours) or 0 = unknown/other."""
    if not gap_s or gap_s <= 0:
        return 0
    h = gap_s / 3600
    for b in BUCKETS:
        if abs(h - b) <= max(0.1, b * 0.1):
            return b
    return 0


def interval_at(rows, T):
    """rows = sorted [(t, f)] settlements of one coin; interval (h bucket) in force at settlement T."""
    prev = [t for t, _ in rows if t < T - 60]
    if prev:
        return bucket(T - max(prev))
    nxt = [t for t, _ in rows if t > T + 60]
    return bucket(min(nxt) - T) if nxt else 0


def lab(b):
    return f"{b}h" if b else "?"


def stats(xs):
    if not xs:
        return None
    s = sorted(xs)
    return {"n": len(xs), "mean": stt.mean(xs), "med": s[len(s) // 2], "win": sum(1 for x in xs if x > 0) / len(xs)}


def fmt(s):
    if not s:
        return "n    0"
    return (f"n {s['n']:4d} mean {s['mean'] * 100:+6.2f}% med {s['med'] * 100:+6.2f}% win {s['win'] * 100:3.0f}%")


def ex_top3(rows):
    """rows = [(net, coin)] -> mean without the 3 coins with the most summed net."""
    by = {}
    for x, c in rows:
        by[c] = by.get(c, 0.0) + x
    if len(by) < 5:
        return None
    top = sorted(by, key=lambda c: -by[c])[:3]
    ex = [x for x, c in rows if c not in top]
    return (stt.mean(ex), ",".join(top)) if ex else None


def table(title, cells, mid=None):
    """cells = {(bucket, hold_label): [(net, coin, t)]}"""
    print(f"\n=== {title} ===")
    holds = []
    for _, h in cells:
        if h not in holds:
            holds.append(h)
    for b in sorted({b for b, _ in cells}, key=lambda x: (x == 0, x)):
        coins = {c for (bb, _), rs in cells.items() if bb == b for _, c, _ in rs}
        print(f"  interval {lab(b)} ({len(coins)} coins)")
        for h in holds:
            rs = cells.get((b, h)) or []
            if not rs:
                continue
            xs = [x for x, _, _ in rs]
            line = f"    {h:<14} {fmt(stats(xs))}"
            if mid is not None:
                h1 = stats([x for x, _, t in rs if t < mid])
                h2 = stats([x for x, _, t in rs if t >= mid])
                line += f"  H1 {h1['mean'] * 100:+6.2f}%" if h1 else "  H1    n/a "
                line += f" H2 {h2['mean'] * 100:+6.2f}%" if h2 else " H2    n/a"
            e = ex_top3([(x, c) for x, c, _ in rs])
            if e:
                line += f"  ex-top3 {e[0] * 100:+6.2f}% ({e[1]})"
            print(line)


# ---------------------------------------------------------------- xv (90 d backtest)
def cmd_xv(a):
    sys.path.insert(0, a.dir)
    import flush
    ca = SimpleNamespace(fee=0.0, min_half_spread=a.min_half_spread, book_mult=1.0, turn_cap=a.turn_cap)
    na = SimpleNamespace(dir=a.dir, venues=a.venues, thr=a.thr, cap=a.cap, turn_cap=a.turn_cap)
    evs, cov = fundxv.load(na)
    fund = {}
    for v in a.venues.split(","):
        p = os.path.join(a.dir, f"xv_{v}.json")
        if os.path.exists(p):
            fund[v] = {s: sorted((int(t), f) for t, f in rows) for s, rows in json.load(open(p))["funding"].items()}
    if not evs:
        print("no events with bars")
        return 1
    t0, t1 = evs[0]["T"], evs[-1]["T"]
    mid = t0 + (t1 - t0) / 2
    for e in evs:
        e["iv"] = interval_at(fund.get(e["v"], {}).get(e["sym"], []), e["T"])
    days = max((t1 - t0) / 86400, 1)
    print(f"FUNDING INTERVAL x HOLD, BACKTEST: {len(evs)} settlements |f| >= {a.thr}% with bars, "
          f"{time.strftime('%Y-%m-%d', time.gmtime(t0))} .. {time.strftime('%Y-%m-%d', time.gmtime(t1))} ({days:.0f} d), "
          f"${a.cap:,.0f}/trade, FADE from the T bar open, net of fees + spread + impact")
    cnt = {}
    for e in evs:
        cnt[(e["v"], e["iv"])] = cnt.get((e["v"], e["iv"]), 0) + 1
    print("settlements by venue x interval: " + "; ".join(
        f"{v} " + " ".join(f"{lab(b)} {cnt[(v, b)]}" for b in (1, 2, 4, 8, 0) if (v, b) in cnt)
        for v in a.venues.split(",") if any(k[0] == v for k in cnt)))
    for th in a.groups:
        for name, vs in (("your accounts", fundxv.ACCOUNTS), ("all venues", fundxv.VENUES)):
            cells = {}
            for e in evs:
                if e["v"] not in vs or abs(e["f"]) * 100 < th:
                    continue
                for h in HOLDS_M:
                    r = fundxv.trade(e, ("FADE", h), na, ca, flush)
                    if r:
                        cells.setdefault((e["iv"], f"FADE T->+{h}m"), []).append((r["net"], e["base"], e["T"]))
            table(f"|f| >= {th:g}% {name}", cells, mid)
    print("\nNote: 1m bar opens (T bar open = first trade after T, optimistic); halves split at the middle date.")
    return 0


# ---------------------------------------------------------------- shared: interval lookup from the venue APIs
class Intervals:
    def __init__(self, days=3):
        self.cache, self.days = {}, days

    def get(self, v, sym, T):
        k = (v, sym)
        if k not in self.cache or (self.cache[k] and max(t for t, _ in self.cache[k]) < T - 60):
            rows = []
            try:
                A = fundxv.ADAPT[v]()
                rows = A.funding(sym, int(T - self.days * 86400))
            except Exception as e:  # noqa: BLE001
                print(f"  funding history {v} {sym}: {e}"[:160], flush=True)
            if v == "hl" and not rows:
                rows = [(T - 3600, 0.0), (T, 0.0)]       # Hyperliquid funds every hour
            self.cache[k] = sorted(rows)
        return interval_at(self.cache[k], T)


# ---------------------------------------------------------------- rec (live recorder)
def cmd_rec(a):
    import fundlive
    snaps, done = fundlive.load(a.live)
    if not done:
        print("no finished settlements")
        return 1
    iv = Intervals()
    cells = {}
    n_tag = {}
    evs = sorted(done.values(), key=lambda e: e["T"])
    for i, e in enumerate(evs, 1):
        f = e["f_paid"] if e.get("f_paid") is not None else e["f_pred"]
        if abs(f) * 100 < a.thr or e["v"] not in a.venues.split(","):
            continue
        b = iv.get(e["v"], e["sym"], e["T"])
        n_tag[b] = n_tag.get(b, 0) + 1
        d = -1 if f > 0 else 1
        fee = fundxv.FEES[e["v"]]
        S = snaps.get(e["id"], {})
        p_in = fundlive.price(S.get(1), -d, a.size)
        if p_in:
            for x in (60, 120, 300, 900, 3600):
                p_out = fundlive.price(S.get(x), d, a.size)
                if p_out:
                    net = -d * (p_out / p_in - 1) - 2 * fee
                    cells.setdefault((b, f"BOOK +1s->+{x // 60}m"), []).append((net, e["base"], e["T"]))
        op = {int(t): o for t, o in (e.get("bars") or [])}
        p0 = op.get(e["T"])
        if p0:
            for h in HOLDS_M:
                p1 = op.get(e["T"] + h * 60)
                if p1:
                    net = -d * (p1 / p0 - 1) - 2 * fee
                    cells.setdefault((b, f"BAR T->+{h}m"), []).append((net, e["base"], e["T"]))
        if i % 50 == 0:
            print(f"  tagged {i}/{len(evs)}", flush=True)
    t0, t1 = evs[0]["T"], evs[-1]["T"]
    print(f"FUNDING INTERVAL x HOLD, LIVE RECORDER: {sum(n_tag.values())} settlements |f| >= {a.thr}% on "
          f"{a.venues}, {time.strftime('%m-%d %H:%M', time.gmtime(t0))} .. {time.strftime('%m-%d %H:%M', time.gmtime(t1))} "
          f"UTC; by interval: " + ", ".join(f"{lab(b)} {n}" for b, n in sorted(n_tag.items())))
    print(f"BOOK rows = ${a.size:,.0f} VWAP on the real book read at T+1 s and at the exit read; BAR rows = 1m bar opens; "
          f"taker fees both sides, no funding (fade enters after T).")
    print("Caveat: before the 12-10 feed fix the recorder cached Bitget/MEXC next times, so coins that moved to 1 h "
          "funding mid-run are under-sampled.")
    table(f"|f| >= {a.thr:g}% recorder", cells, t0 + (t1 - t0) / 2)
    return 0


# ---------------------------------------------------------------- books (drift paper/live books)
def cmd_books(a):
    iv = Intervals()
    for d in [x for x in a.dirs.split(",") if x]:
        p = os.path.join(d, "trades.jsonl")
        if not os.path.exists(p):
            print(f"\n{d}: no trades")
            continue
        rows = []
        for ln in open(p):
            try:
                rows.append(json.loads(ln))
            except ValueError:
                pass
        enters = {r["id"]: r for r in rows if r.get("k") == "enter"}
        seen, closes = set(), []
        for r in rows:
            if r.get("k") == "close" and r.get("id") not in seen:
                seen.add(r.get("id"))
                closes.append(r)
        start = [r for r in rows if r.get("k") == "start"]
        cfg = (start[-1].get("cfg") if start else {}) or {}
        cells, byv = {}, {}
        for c in closes:
            e = enters.get(c["id"]) or {}
            T = e.get("T") or c.get("T")
            if not T:
                continue
            b = iv.get(c["v"], c["sym"], T)
            hold = f"{cfg.get('mode', '?')} {int((cfg.get('exit_s') or 0) // 60)}m"
            x = (c.get("ret_pct") or 0) / 100
            cells.setdefault((b, hold), []).append((x, c["sym"], T))
            byv.setdefault((b, c["v"]), []).append((x, c.get("net") or 0.0))
        print(f"\n{d} ({'LIVE' if cfg.get('real') else 'paper'}, {len(closes)} closed; net % per trade after fees)")
        table(f"{os.path.basename(d)} by interval", cells)
        for (b, v), xs in sorted(byv.items()):
            print(f"      {lab(b):>3} {v:<7} {fmt(stats([x for x, _ in xs]))}  net ${sum(n for _, n in xs):+,.2f}")
    return 0


# ---------------------------------------------------------------- size (size sweep on recorder books)
def interp_px(sn, side, usd):
    """VWAP for usd from one recorder book read: touch (size 0) + the recorded $2k/$10k/$30k VWAPs, linear in size
    between them (the recorder keeps only those points). None past $30k or past where the book ran out."""
    if not sn:
        return None
    import fundlive
    pts = [(0, sn["ask"] if side > 0 else sn["bid"])]
    for z in fundlive.SIZES:
        px = fundlive.price(sn, side, z)
        if px is None:
            break
        pts.append((z, px))
    for (z0, p0), (z1, p1) in zip(pts, pts[1:]):
        if z0 <= usd <= z1:
            return p0 + (p1 - p0) * (usd - z0) / (z1 - z0)
    return None


def cmd_size(a):
    """Largest size that keeps the full mean edge: FADE +1 s -> +exit on the recorder's real book reads, VWAP at each
    size, by interval group (>= --min-iv h vs all) and venue set. 'same trades' = mean on the settlements that fill at
    every size up to that one, so the drop is size cost, not a different sample."""
    import fundlive
    snaps, done = fundlive.load(a.live)
    iv = Intervals()
    sets = {"bitget": {"bitget"}, "accounts": set(fundxv.ACCOUNTS), "all venues": set(fundxv.VENUES)}
    evs = sorted(done.values(), key=lambda e: e["T"])
    rows = []           # (venue, base, T, interval, {size: net or None})
    for i, e in enumerate(evs, 1):
        f = e["f_paid"] if e.get("f_paid") is not None else e["f_pred"]
        if abs(f) * 100 < a.thr:
            continue
        b = iv.get(e["v"], e["sym"], e["T"])
        d = -1 if f > 0 else 1
        fee = fundxv.FEES[e["v"]]
        S = snaps.get(e["id"], {})
        nets = {}
        for z in a.sizes:
            p_in, p_out = interp_px(S.get(1), -d, z), interp_px(S.get(a.exit), d, z)
            nets[z] = (-d * (p_out / p_in - 1) - 2 * fee) if p_in and p_out else None
        rows.append((e["v"], e["base"], e["T"], b, nets))
        if i % 50 == 0:
            print(f"  tagged {i}/{len(evs)}", flush=True)
    if not rows:
        print("no settlements")
        return 1
    t0, t1 = rows[0][2], rows[-1][2]
    print(f"SIZE SWEEP, FADE +1s -> +{a.exit // 60}m on recorder books: {len(rows)} settlements |f| >= {a.thr}%, "
          f"{time.strftime('%m-%d %H:%M', time.gmtime(t0))} .. {time.strftime('%m-%d %H:%M', time.gmtime(t1))} UTC")
    print("VWAP between the recorded points (touch, $2k, $10k, $30k) is interpolated linearly; nothing above $30k. "
          "Taker fees both sides, no funding. Interval = gap to the coin's previous settlement.")
    groups = [(f">= {a.min_iv:g} h funding", lambda b: b >= a.min_iv), ("all intervals", lambda b: True),
              (f"< {a.min_iv:g} h funding", lambda b: 0 < b < a.min_iv)]
    for gname, gok in groups:
        for sname, vs in sets.items():
            R = [r for r in rows if r[0] in vs and gok(r[3])]
            if not R:
                continue
            print(f"\n=== {gname}, {sname}: {len(R)} settlements ({len({r[1] for r in R})} coins) ===")
            print("    size    filled  mean     med    win   $/trade  $ total   ex-top3   same-trades mean")
            for k, z in enumerate(a.sizes):
                xs = [(r[4][z], r[1]) for r in R if r[4][z] is not None]
                st = stats([x for x, _ in xs])
                same = [r[4][z] for r in R if all(r[4][y] is not None for y in a.sizes[:k + 1])]
                e3 = ex_top3(xs)
                if not st:
                    print(f"  ${z:>7,}  {0:3d}/{len(R):<3d}  (no fills)")
                    continue
                print(f"  ${z:>7,}  {st['n']:3d}/{len(R):<3d} {st['mean'] * 100:+6.2f}% {st['med'] * 100:+6.2f}% "
                      f"{st['win'] * 100:3.0f}%  {st['mean'] * z:+7.2f} {st['mean'] * z * st['n']:+9.0f}  "
                      + (f"{e3[0] * 100:+6.2f}%" if e3 else "   n/a ")
                      + (f"   {stt.mean(same) * 100:+6.2f}% (n {len(same)})" if same else ""))
    return 0


# ---------------------------------------------------------------- sides (fade longs vs shorts by interval)
def side_tables(rows, title, sets, size, mid=None, names=None):
    """rows = [(venue, coin, T, interval, side 'long'|'short', net frac)] -> tables per interval group x venue set.
    mid = split time for a halves column (first half / second half mean)."""
    groups = [("4 h", lambda b: b == 4), ("8 h", lambda b: b == 8), (">= 4 h (4 + 8)", lambda b: (b or 0) >= 4),
              ("< 4 h (reference)", lambda b: 0 < (b or 0) < 4), ("ALL intervals (incl. 1/2 h, unknown)", lambda b: True)]
    print(f"\n##### {title}")
    for gname, gok in groups:
        for sname, vs in sets.items():
            R = [r for r in rows if r[0] in vs and gok(r[3])]
            if not R:
                continue
            print(f"\n  === {gname}, {sname} ===")
            for side in ("long", "short", "both"):
                nm = (names or {}).get(side, side)
                xs = [(r[5], r[1]) for r in R if side == "both" or r[4] == side]
                st = stats([x for x, _ in xs])
                if not st:
                    print(f"    {nm:<5}  n    0")
                    continue
                e3 = ex_top3(xs)
                coins = len({c for _, c in xs})
                hv = ""
                if mid is not None:
                    h1 = [r[5] for r in R if (side == "both" or r[4] == side) and r[2] < mid]
                    h2 = [r[5] for r in R if (side == "both" or r[4] == side) and r[2] >= mid]
                    hv = "  halves " + " / ".join(f"{stt.mean(h) * 100:+.2f}% (n {len(h)})" if h else "n/a"
                                                  for h in (h1, h2))
                print(f"    {nm:<5}  {fmt(st)}  ${st['mean'] * size * st['n']:+8.0f} at ${size:,.0f} ({coins} coins)"
                      + (f"  ex-top3 {e3[0] * 100:+6.2f}% ({e3[1]})" if e3 else "  ex-top3 n/a") + hv)


def coin_table(rows, title, size, side="short"):
    """--by-coin (12-10, Jerome: put the 1 h coins back? 4 h+ is sparse): per-coin results of the live rule's side
    (fade shorts after negative funding) for < 4 h vs >= 4 h coins on Bitget+Bybit (the live venues) and on all
    accounts, with trades/day over the rows' span. Answers 'is it one coin or the whole group'."""
    rows = [r for r in rows if r[4] == side]
    if not rows:
        return
    t0, t1 = min(r[2] for r in rows), max(r[2] for r in rows)
    days = max((t1 - t0) / 86400, 1 / 24)
    print(f"\n##### {title}: per coin, {side} fades only, span {days:.1f} d")
    for sname, vs in (("bitget+bybit (live venues)", {"bitget", "bybit"}), ("accounts", set(fundxv.ACCOUNTS))):
        for gname, gok in (("< 4 h", lambda b: 0 < (b or 0) < 4), (">= 4 h", lambda b: (b or 0) >= 4),
                           ("unknown interval", lambda b: not b)):
            R = [r for r in rows if r[0] in vs and gok(r[3])]
            if not R:
                continue
            xs = [r[5] for r in R]
            print(f"\n  === {gname}, {sname}: n {len(R)} ({len(R) / days:.1f}/day), mean {stt.mean(xs) * 100:+.2f}%, "
                  f"win {sum(x > 0 for x in xs) / len(xs):.0%}, ${stt.mean(xs) * size * len(xs):+,.0f} at ${size:,.0f} ===")
            by = {}
            for r in R:
                by.setdefault(r[1], []).append(r)
            for c in sorted(by, key=lambda c: -sum(r[5] for r in by[c])):
                cx = [r[5] for r in by[c]]
                ivs = sorted({r[3] or 0 for r in by[c]})
                vns = sorted({r[0] for r in by[c]})
                print(f"    {str(c):<12} n {len(cx):3d}  mean {stt.mean(cx) * 100:+6.2f}%  win {sum(x > 0 for x in cx) / len(cx):4.0%}"
                      f"  ${stt.mean(cx) * size * len(cx):+7.0f}  iv {','.join(f'{b:g}h' if b else '?' for b in ivs)}"
                      f"  {','.join(vns)}")
            if len(by) >= 3:
                top = max(by, key=lambda c: sum(r[5] for r in by[c]))
                ex = [r[5] for r in R if r[1] != top]
                print(f"    without best coin {top}: n {len(ex)} mean {stt.mean(ex) * 100:+.2f}%")


def coin_rows(a, rows, label):
    """--coin X: keep only rows whose coin contains X (AAPL matches AAPL, AAPLX, AAPLUSDT) and print each trade."""
    if not getattr(a, "coin", ""):
        return rows
    c = a.coin.upper()
    rows = [r for r in rows if c in str(r[1]).upper()]
    print(f"\n##### {label}: {c} trades ({len(rows)})")
    for r in sorted(rows, key=lambda r: r[2]):
        f = r[6] if len(r) > 6 and r[6] is not None else None
        print(f"    {time.strftime('%Y-%m-%d %H:%M', time.gmtime(r[2]))}  {r[0]:<7} {str(r[1]):<10} "
              f"f {f * 100:+.3f}%  " if f is not None else
              f"    {time.strftime('%Y-%m-%d %H:%M', time.gmtime(r[2]))}  {r[0]:<7} {str(r[1]):<10} f   n/a    ",
              end="")
        print(f"iv {r[3] or 0:g}h  {r[4]:<5}  net {r[5] * 100:+.2f}%")
    if rows:
        xs = [r[5] for r in rows]
        sh = [r[5] for r in rows if r[4] == "short"]
        print(f"    all: n {len(xs)} mean {stt.mean(xs) * 100:+.2f}% win {sum(x > 0 for x in xs) / len(xs):.0%}"
              + (f"   shorts: n {len(sh)} mean {stt.mean(sh) * 100:+.2f}% win {sum(x > 0 for x in sh) / len(sh):.0%}"
                 if sh else ""))
    return rows


FLIP_NOTE = ("\n  --flip-pos: after POSITIVE funding the trade is a SHORT (row 'pos>S'), after negative funding the usual "
             "fade short (row 'short'); 'both' = short after every extreme settlement")
FLIP_NAMES = {"long": "pos>S"}


def flip_xv(e, h, na, ca, flush):
    """xv trade SHORT after positive funding (same entry T bar open, exit +h m, same costs as fundxv.trade)."""
    size = min(na.cap, na.turn_cap * e["turn60"]) if e["turn60"] > 0 else 0
    if size < 100:
        return None
    ca.fee = fundxv.FEES[e["v"]]
    c = flush.cost_side(size, e["turn60"], None, ca)
    p0, p1 = fundxv.px(e, 0), fundxv.px(e, h)
    if not p0 or not p1:
        return None
    return {"net": -(p1 / p0 - 1) - 2 * c}


def cmd_sides(a):
    """Fade LONGS (after positive funding) vs SHORTS (after negative funding) by funding interval, at $size, hold
    --exit s: recorder book reads (--live), the drift books' own closes + recorder backfill rows (--dirs) and/or the
    90 d xv backtest bars (--xv-dir, 1m bar opens: optimistic fills)."""
    sets = {"bitget": {"bitget"}, "bybit": {"bybit"}, "accounts": set(fundxv.ACCOUNTS), "all venues": set(fundxv.VENUES)}
    if a.xv_dir:
        sys.path.insert(0, a.xv_dir)
        import flush
        ca = SimpleNamespace(fee=0.0, min_half_spread=0.0003, book_mult=1.0, turn_cap=0.02)
        na = SimpleNamespace(dir=a.xv_dir, venues=",".join(fundxv.VENUES), thr=a.thr, cap=a.size, turn_cap=0.02)
        evs, _ = fundxv.load(na)
        fund = {}
        for v in fundxv.VENUES:
            p = os.path.join(a.xv_dir, f"xv_{v}.json")
            if os.path.exists(p):
                fund[v] = {s: sorted((int(t), f) for t, f in rr) for s, rr in json.load(open(p))["funding"].items()}
        h = max(1, a.exit // 60)
        rows = []
        for e in evs:
            if abs(e["f"]) * 100 < a.thr:
                continue
            r = fundxv.trade(e, ("FADE", h), na, ca, flush)
            if r and a.flip_pos and e["f"] > 0:
                r = flip_xv(e, h, na, ca, flush)
            if r:
                rows.append((e["v"], e["base"], e["T"], interval_at(fund.get(e["v"], {}).get(e["sym"], []), e["T"]),
                             "long" if e["f"] > 0 else "short", r["net"], e["f"]))
        rows = coin_rows(a, rows, "BACKTEST")
        if rows and a.by_coin:
            coin_table(rows, "BACKTEST (xv 1m bars, optimistic fills)", a.size)
        if rows:
            rows.sort(key=lambda r: r[2])
            t0, t1 = rows[0][2], rows[-1][2]
            side_tables(rows, f"BACKTEST (xv 1m bars): FADE T bar open -> +{h}m, ${a.size:,.0f}/trade net of fees + "
                              f"spread + impact, |f| >= {a.thr}%, {len(rows)} settlements "
                              f"{time.strftime('%Y-%m-%d', time.gmtime(t0))} .. {time.strftime('%Y-%m-%d', time.gmtime(t1))}"
                              f" (long = after positive funding). T bar open = first trade after T: OPTIMISTIC fill, "
                              f"real books at +1 s were worse on the recorder" + FLIP_NOTE * a.flip_pos, sets, a.size,
                        mid=t0 + (t1 - t0) / 2, names=FLIP_NAMES if a.flip_pos else None)
        else:
            print("backtest: no events with bars")
    if not (a.live or a.dirs):
        return 0
    iv = Intervals()
    if a.live:
        import fundlive
        snaps, done = fundlive.load(a.live)
        rows = []
        for e in sorted(done.values(), key=lambda e: e["T"]):
            f = e["f_paid"] if e.get("f_paid") is not None else e["f_pred"]
            if abs(f) * 100 < a.thr:
                continue
            d = -1 if f > 0 else 1                 # funding receiver; the fade opens the other way
            S = snaps.get(e["id"], {})
            o = d if (a.flip_pos and f > 0) else -d    # open side: fade = -d; --flip-pos shorts after f > 0 too
            p_in, p_out = interp_px(S.get(1), o, a.size), interp_px(S.get(a.exit), -o, a.size)
            if not (p_in and p_out):
                continue
            net = o * (p_out / p_in - 1) - 2 * fundxv.FEES[e["v"]]
            rows.append((e["v"], e["base"], e["T"], iv.get(e["v"], e["sym"], e["T"]), "long" if f > 0 else "short", net, f))
        rows = coin_rows(a, rows, "RECORDER")
        if rows and a.by_coin:
            coin_table(rows, "RECORDER (real book reads)", a.size)
        if rows:
            t0, t1 = rows[0][2], rows[-1][2]
            side_tables(rows, f"RECORDER: FADE +1s -> +{a.exit // 60}m, ${a.size:,.0f} VWAP on real book reads, "
                              f"|f| >= {a.thr}%, {len(rows)} settlements {time.strftime('%m-%d %H:%M', time.gmtime(t0))}"
                              f" .. {time.strftime('%m-%d %H:%M', time.gmtime(t1))} UTC (long = after positive funding)"
                        + FLIP_NOTE * a.flip_pos, sets, a.size, names=FLIP_NAMES if a.flip_pos else None)
        else:
            print("recorder: no settlements")
    for d in [x for x in (a.dirs or "").split(",") if x]:
        for fn, tag in (("backfill.jsonl", "recorder backfill"), ("trades.jsonl", "paper/live trades")):
            p = os.path.join(d, fn)
            if not os.path.exists(p):
                continue
            recs = []
            for ln in open(p):
                try:
                    recs.append(json.loads(ln))
                except ValueError:
                    pass
            enters = {r["id"]: r for r in recs if r.get("k") == "enter"}
            seen, rows = set(), []
            for c in recs:
                if c.get("k") != "close" or c.get("id") in seen:
                    continue
                seen.add(c["id"])
                e = enters.get(c["id"]) or {}
                T, side = e.get("T") or c.get("T"), e.get("side")
                if not T or side is None:
                    continue
                sd = "long" if (side == 1 or str(side).lower() in ("long", "buy")) else "short"
                net = (c.get("ret_pct") or 0) / 100
                if a.flip_pos and sd == "long":    # approx: the same move shorted, fees paid twice more; the book's
                    net = -net - 4 * fundxv.FEES.get(c["v"], 0.0006)   # spread is counted once (gets a bit flattering)
                rows.append((c["v"], c["sym"], T, iv.get(c["v"], c["sym"], T), sd, net, e.get("f")))
            rows = coin_rows(a, rows, f"{d} {tag}")
            if rows and a.by_coin:
                coin_table(rows, f"{d} {tag}", a.size)
            if rows:
                side_tables(rows, f"{d} {tag}: {len(rows)} closed (net % after fees; $ column = mean x $size x n)"
                            + ("\n  --flip-pos: 'pos>S' = the book's long fades re-scored as shorts on the same move "
                               "(-net - 4 x taker fee; spread counted once, so a little flattering)") * a.flip_pos,
                            sets, a.size, names=FLIP_NAMES if a.flip_pos else None)
    return 0


# ---------------------------------------------------------------- rules (12-10: more trades? stops + lower bar)
def _hi_lo(v, sym, a, b):
    """1m bars [a, b) from the venue's public API -> {t: (high, low)}. Bybit/Bitget/Gate/MEXC only."""
    out = {}
    try:
        if v == "bybit":
            j = fundxv.http(f"https://api.bybit.com/v5/market/kline?category=linear&symbol={sym}&interval=1"
                            f"&start={a * 1000}&end={(b - 1) * 1000}&limit=200", gap=fundxv.GAPS[v]) or {}
            for r in (j.get("result") or {}).get("list") or []:
                out[int(r[0]) // 1000] = (float(r[2]), float(r[3]))
        elif v == "bitget":
            j = fundxv.http(f"https://api.bitget.com/api/v2/mix/market/history-candles?symbol={sym}"
                            f"&productType=USDT-FUTURES&granularity=1m&startTime={a * 1000}&endTime={b * 1000}&limit=200",
                            gap=fundxv.GAPS[v]) or {}
            for r in j.get("data") or []:
                out[int(r[0]) // 1000] = (float(r[2]), float(r[3]))
        elif v == "gate":
            j = fundxv.http(f"https://api.gateio.ws/api/v4/futures/usdt/candlesticks?contract={sym}&interval=1m"
                            f"&from={a}&to={b - 60}", gap=fundxv.GAPS[v]) or []
            for r in j if isinstance(j, list) else []:
                out[int(r["t"])] = (float(r["h"]), float(r["l"]))
        elif v == "mexc":
            j = fundxv.http(f"https://contract.mexc.com/api/v1/contract/kline/{sym}?interval=Min1&start={a}&end={b - 60}",
                            gap=fundxv.GAPS[v]) or {}
            d = j.get("data") or {}
            for t, h, l in zip(d.get("time") or [], d.get("high") or [], d.get("low") or []):
                out[int(t)] = (float(h), float(l))
    except Exception as e:  # noqa: BLE001
        print(f"  bars {v} {sym}: {e}"[:160], flush=True)
    return {t: x for t, x in out.items() if a <= t < b}


def _summ(rows, days, size, mid=None):
    """rows = [(net, coin, T)] -> one line: n, n/day, mean, med, win, $/day, ex-top3, halves."""
    if not rows:
        return "n    0"
    xs = [x for x, _, _ in rows]
    st = stats(xs)
    line = f"{fmt(st)}  {len(rows) / days:5.1f}/day  ${st['mean'] * size * len(rows) / days:+7.1f}/day at ${size:,.0f}"
    e3 = ex_top3([(x, c) for x, c, _ in rows])
    line += f"  ex-top3 {e3[0] * 100:+.2f}% ({e3[1]})" if e3 else "  ex-top3 n/a"
    if mid is not None:
        h = [[x for x, _, t in rows if t < mid], [x for x, _, t in rows if t >= mid]]
        line += "  halves " + " / ".join(f"{stt.mean(q) * 100:+.2f}%" if q else "n/a" for q in h)
    return line


GROUPS_IV = [(">= 4 h", lambda b: (b or 0) >= 4), ("1 h", lambda b: b == 1), ("< 4 h (1 + 2 h)", lambda b: 0 < (b or 0) < 4)]


def cmd_rules(a):
    """Jerome 12-10: the live book trades too rarely. (A) 90 d backtest: does a lower funding bar (0.3 / 0.4 %) still
    win, for 4 h+ coins and for hourly coins? (B) live recorder, real books: would a tighter stop (4 % vs 8 %) have
    made the hourly coins pay? Short fades by default (the live book's side)."""
    sides = ("short", "long") if a.side == "both" else (a.side,)
    sets = {"bitget+bybit": {"bitget", "bybit"}, "accounts": set(fundxv.ACCOUNTS)}
    thrs = sorted(a.thrs)
    if a.xv_dir:
        sys.path.insert(0, a.xv_dir)
        import flush
        ca = SimpleNamespace(fee=0.0, min_half_spread=0.0003, book_mult=1.0, turn_cap=0.02)
        na = SimpleNamespace(dir=a.xv_dir, venues=",".join(fundxv.VENUES), thr=min(thrs), cap=a.size, turn_cap=0.02)
        evs, _ = fundxv.load(na)
        fund = {}
        for v in fundxv.VENUES:
            pth = os.path.join(a.xv_dir, f"xv_{v}.json")
            if os.path.exists(pth):
                fund[v] = {k: sorted((int(t), f) for t, f in rr) for k, rr in json.load(open(pth))["funding"].items()}
        h = max(1, a.exit // 60)
        have = {}
        for e in evs:
            for th in thrs:
                if abs(e["f"]) * 100 >= th:
                    have[th] = have.get(th, 0) + 1
        tot = {th: sum(1 for v in fund for rr in fund[v].values() for _, f in rr if abs(f) * 100 >= th) for th in thrs}
        print("BACKTEST coverage (settlements with 1m bars / in the funding files): "
              + ", ".join(f"|f| >= {th:g}%: {have.get(th, 0)}/{tot[th]}" for th in thrs)
              + "  <- if the lower bars are far below 100%, run fundxv.py fetch --thr <lowest> first")
        R = []
        for e in evs:
            sd = "long" if e["f"] > 0 else "short"
            if sd not in sides:
                continue
            r = fundxv.trade(e, ("FADE", h), na, ca, flush)
            if r:
                R.append((e["v"], e["base"], e["T"], interval_at(fund.get(e["v"], {}).get(e["sym"], []), e["T"]),
                          abs(e["f"]) * 100, r["net"]))
        if R:
            t0, t1 = min(r[2] for r in R), max(r[2] for r in R)
            days, mid = max((t1 - t0) / 86400, 1), t0 + (t1 - t0) / 2
            print(f"\n##### (A) BACKTEST 90 d (xv 1m bars): FADE {'/'.join(sides)} T bar open -> +{h}m, ${a.size:,.0f} "
                  f"net of fees + spread + impact, {days:.0f} d. T bar open = OPTIMISTIC fill (see (B) BOOK vs BAR)")
            for gname, gok in GROUPS_IV:
                for sname, vs in sets.items():
                    G = [r for r in R if r[0] in vs and gok(r[3])]
                    if not G:
                        continue
                    print(f"\n  === {gname}, {sname} ===")
                    for th in thrs:
                        print(f"    |f| >= {th:<4g}%      " + _summ([(r[5], r[1], r[2]) for r in G if r[4] >= th], days, a.size, mid))
                    for lo, hi in zip(thrs, thrs[1:]):
                        print(f"    {lo:g}% <= |f| < {hi:g}% (added) "
                              + _summ([(r[5], r[1], r[2]) for r in G if lo <= r[4] < hi], days, a.size, mid))
                    if gname != ">= 4 h" and len(thrs) > 1:
                        for th in thrs:
                            _coins([(r[5], r[1]) for r in G if r[4] >= th], f"|f| >= {th:g}%")
                    if gname != ">= 4 h" and a.coin_table:
                        for th in thrs:
                            _coin_table([(r[5], r[1]) for r in G if r[4] >= th], f"{gname}, {sname}, |f| >= {th:g}%", a.size)
        else:
            print("backtest: no events")
    if not a.live:
        return 0
    import fundlive
    snaps, done = fundlive.load(a.live)
    iv = Intervals()
    cache_p = a.bars_cache
    cache = json.load(open(cache_p)) if cache_p and os.path.exists(cache_p) else {}
    stops = sorted(a.stops)
    rows = []          # (v, coin, T, iv, {stop: net}, book_net, bar_net)
    evs = [e for e in sorted(done.values(), key=lambda e: e["T"]) if e["v"] in a.venues.split(",")]
    for i, e in enumerate(evs, 1):
        f = e["f_paid"] if e.get("f_paid") is not None else e["f_pred"]
        sd = "long" if f > 0 else "short"
        if abs(f) * 100 < min(thrs) or sd not in sides:
            continue
        o = 1 if f > 0 else -1            # fade: long after positive funding, short after negative
        S = snaps.get(e["id"], {})
        p_in, p_out = interp_px(S.get(1), o, a.size), interp_px(S.get(a.exit), -o, a.size)
        if not (p_in and p_out):
            continue
        k = f"{e['v']}|{e['sym']}|{e['T']}"
        if k not in cache:
            cache[k] = {str(t): x for t, x in _hi_lo(e["v"], e["sym"], e["T"], e["T"] + a.exit).items()}
        hl = {int(t): x for t, x in cache[k].items()}
        fee = coin_fee_rec(e["v"])
        base = o * (p_out / p_in - 1) - 2 * fee
        nets = {}
        for sp in stops:
            nets[sp] = base
            if sp <= 0 or not hl:
                continue
            lvl = p_in * (1 - o * sp / 100)                  # short: price up sp %; long: price down sp %
            # first minute: the T bar also holds the pre-entry run-up, so use the book reads at +2..+30 s there,
            # then the 1m bars that start at T+60 s or later
            path = [((S[x]["bid"] + S[x]["ask"]) / 2,) * 2 for x in (2, 5, 10, 30) if S.get(x)]
            path += [hl[t] for t in sorted(hl) if t >= e["T"] + 60]
            for hi_, lo_ in path:
                if (o < 0 and hi_ >= lvl) or (o > 0 and lo_ <= lvl):
                    nets[sp] = -sp / 100 - a.slip - 2 * fee
                    break
        op = {int(t): x for t, x in (e.get("bars") or [])}
        bar = (o * (op[e["T"] + a.exit] / op[e["T"]] - 1) - 2 * fee) if op.get(e["T"]) and op.get(e["T"] + a.exit) else None
        rows.append((e["v"], e["base"], e["T"], iv.get(e["v"], e["sym"], e["T"]), nets, base, bar, bool(hl), abs(f) * 100))
        if i % 50 == 0:
            print(f"  read {i}/{len(evs)}", flush=True)
            if cache_p:
                json.dump(cache, open(cache_p, "w"))
    if cache_p:
        json.dump(cache, open(cache_p, "w"))
    if not rows:
        print("recorder: no settlements")
        return 0
    t0, t1 = min(r[2] for r in rows), max(r[2] for r in rows)
    days, mid = max((t1 - t0) / 86400, 1 / 24), t0 + (t1 - t0) / 2
    nohl = sum(1 for r in rows if not r[7])
    print(f"\n##### (B) RECORDER (real book reads): FADE {'/'.join(sides)} +1s -> +{a.exit // 60}m, ${a.size:,.0f} VWAP, "
          f"{a.venues}, {len(rows)} settlements over {days:.1f} d ({time.strftime('%m-%d %H:%M', time.gmtime(t0))} .. "
          f"{time.strftime('%m-%d %H:%M', time.gmtime(t1))} UTC). Recorder keeps |f| >= 0.5% only (lower bars show only those).")
    print(f"  Stop = 1m high/low from the venue touches entry x (1 +- stop) -> exit there - {a.slip * 100:.1f}% slip; "
          f"{nohl} settlements had no bars (counted with no stop). Stop 0 = none.")
    for gname, gok in GROUPS_IV:
        for sname, vs in sets.items():
            G0 = [r for r in rows if r[0] in vs and gok(r[3])]
            if not G0:
                continue
            print(f"\n  === {gname}, {sname} ===")
            for th in thrs:
                G = [r for r in G0 if r[8] >= th]
                if len(thrs) > 1:
                    print(f"   -- |f| >= {th:g}% --")
                if not G:
                    print("    (none)")
                    continue
                for sp in stops:
                    hit = sum(1 for r in G if sp > 0 and r[4][sp] != r[5])
                    print(f"    stop {sp:>3g}%  " + _summ([(r[4][sp], r[1], r[2]) for r in G], days, a.size, mid)
                          + f"  stopped {hit}")
                both = [r for r in G if r[6] is not None]
                if both:
                    print(f"    fills, same {len(both)} settlements: BOOK +1s {stt.mean(r[5] for r in both) * 100:+.2f}% vs "
                          f"BAR T open {stt.mean(r[6] for r in both) * 100:+.2f}% (bar - book = backtest optimism)")
                if gname != ">= 4 h" and a.coin_table:
                    _coin_table([(r[4][0] if 0 in r[4] else r[5], r[1]) for r in G], f"{gname}, {sname}, |f| >= {th:g}%, no stop", a.size)
                if gname != ">= 4 h":
                    by = {}
                    for r in G:
                        by.setdefault(r[1], []).append(r)
                    show = [sp for sp in stops if sp in (0, 4, 8)] or stops[:2]
                    for c in sorted(by, key=lambda c: -len(by[c])):
                        print(f"      {str(c):<10} n {len(by[c]):3d}  " + "  ".join(
                            f"stop {sp:g}% {stt.mean(r[4][sp] for r in by[c]) * 100:+6.2f}%" for sp in show))
    print("\n  Read with care: few coins and ~2 days; a stop that 'wins' here on one coin (IOTX) is a fit to its two "
          "spikes, not a rule. A rule passes only if it holds in both halves and without the top coin.")
    return 0


def _coin_table(pairs, label, size):
    """12-11 (Jerome: hourly coins at 0.3%, trending coins make the money): every coin, n / win% / mean / total $ at
    `size`, biggest total first, then the overall line."""
    if not pairs:
        return
    by = {}
    for n, c in pairs:
        by.setdefault(c, []).append(n)
    print(f"\n    PER COIN ({label}), ${size:,.0f}/trade, net after fees:")
    print(f"      {'coin':<12} {'n':>5} {'win%':>6} {'mean':>8} {'total $':>10}")
    for c in sorted(by, key=lambda c: -sum(by[c])):
        xs = by[c]
        print(f"      {str(c):<12} {len(xs):5d} {sum(1 for x in xs if x > 0) / len(xs) * 100:5.0f}% "
              f"{stt.mean(xs) * 100:+7.2f}% {sum(xs) * size:+10.0f}")
    xs = [n for n, _ in pairs]
    print(f"      {'ALL (' + str(len(by)) + ' coins)':<12} {len(xs):5d} {sum(1 for x in xs if x > 0) / len(xs) * 100:5.0f}% "
          f"{stt.mean(xs) * 100:+7.2f}% {sum(xs) * size:+10.0f}")


def _coins(pairs, label, top=8):
    """Per-coin n / mean / sum for (net, coin) pairs, biggest n first; the rest folded into one line."""
    if not pairs:
        return
    by = {}
    for n, c in pairs:
        by.setdefault(c, []).append(n)
    order = sorted(by, key=lambda c: (-len(by[c]), c))
    print(f"      per coin at {label}: " + ", ".join(
        f"{c} n{len(by[c])} {stt.mean(by[c]) * 100:+.2f}%" for c in order[:top])
        + (f", others ({len(order) - top} coins) n{sum(len(by[c]) for c in order[top:])} "
           f"{stt.mean([x for c in order[top:] for x in by[c]]) * 100:+.2f}%" if len(order) > top else ""))


# ---------------------------------------------------------------- predict (12-10, Jerome: ZETA / IOTX run or fade?)
PRED_FEATS = [
    ("run15", "price run INTO T over the last 15 min, in the funding-pressure direction (+ = ran as usual)"),
    ("run60", "same over the last 60 min (backtest only; the recorder starts at T-15m)"),
    ("absf", "|funding| at this settlement, %"),
    ("df", "|f| now minus |f| at the previous settlement, pts (+ = funding getting more extreme)"),
    ("prev1", "net of the previous settlement's fade on this coin+venue (closed before T)"),
    ("prev3", "mean net of the last 3 fades on this coin+venue"),
]
HOUR_BINS = [("00-08 UTC", 0, 8), ("08-16 UTC", 8, 16), ("16-24 UTC", 16, 24)]


def _add_streaks(R, exit_s):
    """R rows dicts with v, sym, T, net -> adds prev1 / prev3 from earlier trades on the same coin+venue that
    closed by T (no look-ahead)."""
    by = {}
    for r in sorted(R, key=lambda r: r["T"]):
        h = by.setdefault((r["v"], r["sym"]), [])
        done = [x for x in h if x["T"] + exit_s <= r["T"]]
        r["prev1"] = done[-1]["net"] if done else None
        r["prev3"] = stt.mean(x["net"] for x in done[-3:]) if len(done) >= 3 else None
        h.append(r)


def _side_stats(xs):
    return f"n {len(xs):4d} {stt.mean(xs) * 100:+6.2f}%" if xs else "n    0     n/a"


def _pred_block(R, title, mid, days, size, coins_loo=True, fixed=None):
    """One block: every feature split at its HALF-1 median (prev1/prev3 at 0), mean net above / below in each half,
    walk-forward pick (side with the better half-1 mean) scored on half 2, and leave-one-coin-out on half 2.
    fixed = {feat: (cut, side)} from another sample (recorder check) instead of learning here."""
    if not R:
        return {}
    H1, H2 = [r for r in R if r["T"] < mid], [r for r in R if r["T"] >= mid]
    allm = lambda q: stt.mean(r["net"] for r in q) * 100 if q else float("nan")
    print(f"\n  === {title}: n {len(R)} ({len(R) / days:.1f}/day), all {allm(R):+.2f}%, halves {allm(H1):+.2f}% / {allm(H2):+.2f}% ===")
    picks = {}
    for k, _ in PRED_FEATS:
        have = [r for r in R if r.get(k) is not None]
        if len(have) < 10:
            print(f"    {k:<6} too few ({len(have)})")
            continue
        h1 = [r for r in have if r["T"] < mid]
        h2 = [r for r in have if r["T"] >= mid]
        if fixed is not None:
            if k not in fixed:
                continue
            cut, side = fixed[k]
        else:
            if len(h1) < 6:
                continue
            cut = 0.0 if k in ("prev1", "prev3") else stt.median(r[k] for r in h1)
            hi1 = [r["net"] for r in h1 if r[k] > cut]
            lo1 = [r["net"] for r in h1 if r[k] <= cut]
            side = "above" if (stt.mean(hi1) if hi1 else -9) >= (stt.mean(lo1) if lo1 else -9) else "below"
        picks[k] = (cut, side)
        sel = (lambda r: r[k] > cut) if side == "above" else (lambda r: r[k] <= cut)
        unit = 100 if k in ("run15", "run60", "prev1", "prev3") else 1
        parts = []
        for nm, q in (("H1", h1), ("H2", h2)):
            parts.append(f"{nm} above {_side_stats([r['net'] for r in q if r[k] > cut])} | below "
                         f"{_side_stats([r['net'] for r in q if r[k] <= cut])}")
        take2 = [r["net"] for r in h2 if sel(r)]
        line = (f"    {k:<6} cut {cut * unit:+.2f}{'%' if unit == 100 else ''}  " + "   ".join(parts)
                + f"\n           pick '{side}' -> H2 traded {_side_stats(take2)} vs H2 all {_side_stats([r['net'] for r in h2])}")
        if coins_loo:
            cs = sorted({r["base"] for r in h2})
            loo = []
            for c in cs:
                q = [r["net"] for r in h2 if sel(r) and r["base"] != c]
                if q:
                    loo.append((stt.mean(q) * 100, c))
            if len(loo) > 1:
                w = min(loo)
                line += f", LOO-coin worst {w[0]:+.2f}% (without {w[1]})"
        print(line)
    hb = []
    for nm, lo, hi in HOUR_BINS:
        f = lambda r: lo <= time.gmtime(r["T"]).tm_hour < hi
        hb.append(f"{nm}: H1 {_side_stats([r['net'] for r in H1 if f(r)])} H2 {_side_stats([r['net'] for r in H2 if f(r)])}")
    print("    hour   " + "\n           ".join(hb))
    return picks


def cmd_predict(a):
    """Jerome 12-10: on single coins (ZETA, IOTX) can a simple observable tell whether a settlement fades or runs?
    Few candidates on purpose: run-in into T (15 / 60 min), funding level, funding change since the last settlement,
    the last fade's result (streak), time of day. Each split at its half-1 median, picked on half 1, scored on half 2,
    leave-one-coin-out; then the backtest's pooled cut + side applied to the recorder's real books."""
    sides = ("short", "long") if a.side == "both" else (a.side,)
    vs_ok = set(a.venues.split(","))
    want = [c.strip().upper() for c in a.coins.split(",") if c.strip()]
    sys.path.insert(0, a.xv_dir)
    import flush
    ca = SimpleNamespace(fee=0.0, min_half_spread=0.0003, book_mult=1.0, turn_cap=0.02)
    na = SimpleNamespace(dir=a.xv_dir, venues=",".join(v for v in fundxv.VENUES if v in vs_ok), thr=a.thr, cap=a.size,
                         turn_cap=0.02)
    evs, _ = fundxv.load(na)
    fund = {}
    for v in vs_ok:
        pth = os.path.join(a.xv_dir, f"xv_{v}.json")
        if os.path.exists(pth):
            fund[v] = {k: sorted((int(t), f) for t, f in rr) for k, rr in json.load(open(pth))["funding"].items()}
    h = max(1, a.exit // 60)
    R = []
    for e in evs:
        sd = "long" if e["f"] > 0 else "short"
        if sd not in sides:
            continue
        r = fundxv.trade(e, ("FADE", h), na, ca, flush)
        if not r:
            continue
        rows = fund.get(e["v"], {}).get(e["sym"], [])
        s = 1 if e["f"] < 0 else -1                       # pressure direction: f < 0 pushes price up into T
        op, T = e["p"], e["T"]
        prev = [f for t, f in rows if t < T]
        R.append({"v": e["v"], "sym": e["sym"], "base": e["base"], "T": T, "net": r["net"],
                  "iv": interval_at(rows, T), "absf": abs(e["f"]) * 100,
                  "run15": s * (op[T] / op[T - 15 * 60] - 1) if op.get(T - 15 * 60) else None,
                  "run60": s * (op[T] / op[T - 60 * 60] - 1) if op.get(T - 60 * 60) else None,
                  "df": abs(e["f"]) * 100 - abs(prev[-1]) * 100 if prev else None})
    _add_streaks(R, a.exit)
    if not R:
        print("backtest: no trades")
        return 0
    t0, t1 = min(r["T"] for r in R), max(r["T"] for r in R)
    days, mid = max((t1 - t0) / 86400, 1), t0 + (t1 - t0) / 2
    print(f"##### PREDICT run-or-fade: 90 d backtest FADE {'/'.join(sides)} T bar open -> +{h}m, |f| >= {a.thr:g}%, "
          f"{','.join(sorted(vs_ok))}, ${a.size:,.0f}, {days:.0f} d. Net > 0 = it faded (paid), < 0 = it ran on.")
    print("  Features (all known at T):")
    for k, d in PRED_FEATS:
        print(f"    {k:<6} {d}")
    print("  Each split at its half-1 median (streaks at 0); 'pick' = the better side on half 1, scored on half 2."
          " A rule counts only if the picked side beats 'H2 all' in H2 and LOO-coin stays positive.")
    pooled = {}
    for gname, gok in GROUPS_IV:
        G = [r for r in R if gok(r["iv"])]
        pooled[gname] = (_pred_block(G, f"BACKTEST {gname} pooled", mid, days, a.size), G)
    by = {}
    for r in R:
        by.setdefault(r["base"], []).append(r)
    show = [c for c in want if c in by] + [c for c in sorted(by, key=lambda c: -len(by[c]))
                                          if c not in want and len(by[c]) >= a.min_n][:a.top]
    for c in show:
        G = by[c]
        ts = sorted(r["T"] for r in G)
        _pred_block(G, f"BACKTEST coin {c} ({'/'.join(sorted({r['v'] for r in G}))}; iv "
                       f"{'/'.join(str(x) for x in sorted({r['iv'] for r in G if r['iv']}))} h)",
                    ts[len(ts) // 2], max((ts[-1] - ts[0]) / 86400, 1), a.size, coins_loo=False)
    for c in want:
        if c not in by:
            print(f"\n  coin {c}: no backtest trades at |f| >= {a.thr:g}%")
    if not a.live:
        return 0
    # ---- recorder check: same features on real book reads; backtest pooled cut + side applied, nothing refit
    import fundlive
    snaps, done = fundlive.load(a.live)
    iv = Intervals()
    L = []
    for e in sorted(done.values(), key=lambda e: e["T"]):
        if e["v"] not in vs_ok:
            continue
        f = e["f_paid"] if e.get("f_paid") is not None else e["f_pred"]
        sd = "long" if f > 0 else "short"
        if abs(f) * 100 < a.thr or sd not in sides:
            continue
        o = 1 if f > 0 else -1
        S = snaps.get(e["id"], {})
        p_in, p_out = interp_px(S.get(1), o, a.size), interp_px(S.get(a.exit), -o, a.size)
        if not (p_in and p_out):
            continue
        mid_ = lambda x: (S[x]["bid"] + S[x]["ask"]) / 2 if S.get(x) and S[x].get("bid") and S[x].get("ask") else None
        m0, m15 = mid_(-3) or mid_(-5), mid_(-900)
        s = 1 if f < 0 else -1
        b = iv.get(e["v"], e["sym"], e["T"])
        hist = getattr(iv, "cache", {}).get((e["v"], e["sym"])) or []
        prev = [x for t, x in hist if t < e["T"] - 60]
        L.append({"v": e["v"], "sym": e["sym"], "base": e["base"], "T": e["T"], "iv": b, "absf": abs(f) * 100,
                  "net": o * (p_out / p_in - 1) - 2 * coin_fee_rec(e["v"]),
                  "run15": s * (m0 / m15 - 1) if (m0 and m15) else None, "run60": None,
                  "df": abs(f) * 100 - abs(prev[-1]) * 100 if prev else None})
    _add_streaks(L, a.exit)
    if not L:
        print("\nrecorder: no settlements")
        return 0
    t0, t1 = min(r["T"] for r in L), max(r["T"] for r in L)
    d2, m2 = max((t1 - t0) / 86400, 1 / 24), t0 + (t1 - t0) / 2
    print(f"\n##### RECORDER CHECK (real books +1s -> +{a.exit // 60}m, {len(L)} settlements, {d2:.1f} d): the backtest's "
          f"POOLED cut + side per group applied as is (no refit). Streaks need earlier recorder rows, so few early on.")
    for gname, gok in GROUPS_IV:
        G = [r for r in L if gok(r["iv"])]
        _pred_block(G, f"RECORDER {gname}", m2, d2, a.size, fixed=pooled[gname][0] if gname in pooled else {})
    byl = {}
    for r in L:
        byl.setdefault(r["base"], []).append(r)
    for c in want:
        G = byl.get(c, [])
        grp = "1 h" if G and G[0]["iv"] == 1 else ">= 4 h"
        if G:
            _pred_block(G, f"RECORDER coin {c} (pooled {grp} backtest cut)", m2, d2, a.size, coins_loo=False,
                        fixed=pooled.get(grp, ({}, []))[0])
    print("\n  Read with care: ~6 candidate splits x groups x coins = many looks; expect one or two to 'pass' by chance."
          " Trust only a rule that passes H2, LOO, and the recorder in the same direction.")
    return 0


# ---------------------------------------------------------------- sizing (12-10, Jerome: bigger trades on big |f|?)
def _wsplit(caps, ws, room, min_n):
    """trader.split_sizes with weights: shares proportional to w, a trade capped below its share keeps its cap and
    the rest is shared again; weakest (last) dropped while a share is under min_n."""
    k = len(caps)
    while k:
        live, left, out = list(range(k)), max(room, 0.0), [0.0] * len(caps)
        while live:
            W = sum(ws[i] for i in live)
            small = [i for i in live if caps[i] <= left * ws[i] / W]
            if not small:
                for i in live:
                    out[i] = left * ws[i] / W
                break
            for i in small:
                out[i] = caps[i]
                left -= caps[i]
            live = [i for i in live if i not in small]
        if min(out[:k]) >= min_n:
            return out
        k -= 1
    return [0.0] * len(caps)


def _simulate(evs, start, cap, lev, bthr, mult, cap_mult, exit_s, min_n=200.0, halt=0.10, use=0.9):
    """evs = [{T, absf, depth, price(size) -> net or None}] -> one book: same-T entries sized from one free-margin
    read (free x use x lev), weighted even split (weight mult when |f| >= bthr), per-trade cap = min(cap (x mult if
    cap_mult), depth cap), close at T + exit_s, compounding, 10% day-loss halt. One pooled account."""
    eq, peak, dd = start, start, 0.0
    opn, trades, halted, day, day0, day_pnl = [], [], set(), None, start, 0.0
    byT = {}
    for e in evs:
        byT.setdefault(e["T"], []).append(e)
    for T in sorted(byT):
        for o in sorted([o for o in opn if o[0] <= T]):
            eq += o[2]
            day_pnl += o[2]
            peak = max(peak, eq)
            dd = min(dd, eq / peak - 1)
        opn = [o for o in opn if o[0] > T]
        d = time.strftime("%Y-%m-%d", time.gmtime(T))
        if d != day:
            day, day0, day_pnl = d, eq, 0.0
        if day_pnl <= -halt * day0:
            halted.add(d)
            continue
        free = eq - sum(o[1] for o in opn)
        sig = sorted(byT[T], key=lambda e: -e["absf"])
        ws = [mult if e["absf"] >= bthr else 1.0 for e in sig]
        caps = [min(cap * (w if cap_mult else 1.0), e["depth"]) for e, w in zip(sig, ws)]
        sizes = _wsplit(caps, ws, free * use * lev, min_n)
        for e, w, z in zip(sig, ws, sizes):
            if z < min_n:
                continue
            net = e["price"](z)
            if net is None:
                continue
            opn.append((T + exit_s, z / lev, z * net))
            trades.append((T, net, z, w > 1))
    for o in sorted(opn):
        eq += o[2]
        peak = max(peak, eq)
        dd = min(dd, eq / peak - 1)
    return eq, dd, trades, halted


def _sizing_table(evs, a, title):
    if not evs:
        print(f"\n  {title}: no events")
        return
    t0, t1 = min(e["T"] for e in evs), max(e["T"] for e in evs)
    days, mid = max((t1 - t0) / 86400, 1 / 24), t0 + (t1 - t0) / 2
    print(f"\n  === {title}: {len(evs)} signals, {days:.1f} d, {len(evs) / days:.1f}/day "
          f"(|f| >= {min(a.bthrs):g}%: {sum(1 for e in evs if e['absf'] >= min(a.bthrs))}) ===")
    hdr = (f"    {'rule':<26} {'n':>4} {'boost':>5} {'mean':>7} {'avg $sz':>8} {'P&L $':>9} {'$/day':>8} {'final eq':>9} "
           f"{'maxDD':>7} {'H1 $':>8} {'H2 $':>8} halts")
    for st in a.start_eqs:
        print(f"   start equity ${st:,.0f}, cap ${a.cap:,.0f}, {a.lev:g}x, use 90% free margin, even split, 10% day halt")
        print(hdr)
        rules = [("flat", 99.0, 1.0, False)]
        for bt in a.bthrs:
            for m in a.mults:
                rules.append((f"x{m:g} at |f|>={bt:g}", bt, m, False))
                if a.cap_mult:
                    rules.append((f"x{m:g} at |f|>={bt:g} cap x{m:g}", bt, m, True))
        for name, bt, m, cm in rules:
            eq, dd, tr, hl = _simulate(evs, st, a.cap, a.lev, bt, m, cm, a.exit)
            if not tr:
                print(f"    {name:<26} no trades")
                continue
            pnl = [z * n for _, n, z, _ in tr]
            h1 = sum(z * n for t, n, z, _ in tr if t < mid)
            print(f"    {name:<26} {len(tr):4d} {sum(1 for x in tr if x[3]):5d} {stt.mean(n for _, n, _, _ in tr) * 100:+6.2f}% "
                  f"{stt.mean(z for _, _, z, _ in tr):8,.0f} {sum(pnl):+9,.0f} {sum(pnl) / days:+8.1f} {eq:9,.0f} "
                  f"{dd * 100:6.1f}% {h1:+8,.0f} {sum(pnl) - h1:+8,.0f} {len(hl)}")


def _depth_rec(S1, o, mid, slip):
    """largest $ (grid) whose entry VWAP is within slip % of mid on the +1 s read; 0 if even $200 isn't."""
    best = 0.0
    for z in [200, 500, 1000, 1500, 2000, 3000, 4000, 5000, 7500, 10000, 15000, 20000, 30000]:
        p = interp_px(S1, o, z)
        if p is None or abs(p / mid - 1) * 100 > slip:
            break
        best = float(z)
    return best


def cmd_sizing(a):
    """Jerome 12-10: keep entry at 0.5% but trade bigger when |f| is big (predict: |f| >= ~0.8% passed H2, LOO and
    the recorder). Replays the live book's sizing (cap, leverage, 90% free margin, even split, day halt, compounding)
    flat vs x1.5 / x2 / x3 when |f| >= 0.8 / 1%, on the 90 d backtest and the recorder. Short fades, >= 4 h coins."""
    vs_ok = set(a.venues.split(","))
    sides = ("short", "long") if a.side == "both" else (a.side,)
    ivok = lambda b: (b or 0) >= a.min_iv
    print(f"##### SIZING: FADE {'/'.join(sides)} +{a.exit // 60}m, |f| >= {a.thr:g}%, interval >= {a.min_iv:g} h, "
          f"{','.join(sorted(vs_ok))} as ONE pooled account (live has one account per venue). 'boost' = trades sized up; "
          f"'mean' = mean net % per trade at its size; maxDD on closed-trade equity. No 8% stop modelled (none hit at 8% "
          f"in the recorder's 4 h+ rows).")
    if a.xv_dir:
        sys.path.insert(0, a.xv_dir)
        import flush
        na = SimpleNamespace(dir=a.xv_dir, venues=",".join(v for v in fundxv.VENUES if v in vs_ok), thr=a.thr, cap=a.cap,
                             turn_cap=0.02)
        evs, _ = fundxv.load(na)
        fund = {}
        for v in vs_ok:
            pth = os.path.join(a.xv_dir, f"xv_{v}.json")
            if os.path.exists(pth):
                fund[v] = {k: sorted((int(t), f) for t, f in rr) for k, rr in json.load(open(pth))["funding"].items()}
        h = max(1, a.exit // 60)
        X = []
        for e in evs:
            sd = "long" if e["f"] > 0 else "short"
            if sd not in sides or not ivok(interval_at(fund.get(e["v"], {}).get(e["sym"], []), e["T"])):
                continue
            p0, p1 = e["p"].get(e["T"]), e["p"].get(e["T"] + h * 60)
            if not (p0 and p1) or e["turn60"] <= 0:
                continue
            d = -1 if e["f"] > 0 else 1
            ca = SimpleNamespace(fee=fundxv.FEES[e["v"]], min_half_spread=0.0003, book_mult=1.0, turn_cap=0.02)
            gross = -d * (p1 / p0 - 1)
            X.append({"T": e["T"], "absf": abs(e["f"]) * 100, "depth": 0.02 * e["turn60"],
                      "price": (lambda g, t60, c: lambda z: g - 2 * flush.cost_side(z, t60, None, c))(gross, e["turn60"], ca)})
        print("\n##### (A) BACKTEST 90 d: T bar open -> +exit, cost = fee + spread + sqrt impact on turnover at the size, "
              "depth cap 2% of the last hour's turnover. Bar fills are OPTIMISTIC (~0.7-1 pt/trade vs books).")
        _sizing_table(X, a, "BACKTEST")
    if a.live:
        import fundlive
        snaps, done = fundlive.load(a.live)
        iv = Intervals()
        L = []
        for e in sorted(done.values(), key=lambda e: e["T"]):
            if e["v"] not in vs_ok:
                continue
            f = e["f_paid"] if e.get("f_paid") is not None else e["f_pred"]
            sd = "long" if f > 0 else "short"
            if abs(f) * 100 < a.thr or sd not in sides or not ivok(iv.get(e["v"], e["sym"], e["T"])):
                continue
            o = 1 if f > 0 else -1
            S = snaps.get(e["id"], {})
            S1, SX = S.get(1), S.get(a.exit)
            if not (S1 and SX and S1.get("bid") and S1.get("ask")):
                continue
            fee = coin_fee_rec(e["v"])
            dep = _depth_rec(S1, o, (S1["bid"] + S1["ask"]) / 2, a.slip_cap)

            def price(z, S1=S1, SX=SX, o=o, fee=fee):
                pi, po = interp_px(S1, o, z), interp_px(SX, -o, z)
                return o * (po / pi - 1) - 2 * fee if (pi and po) else None
            L.append({"T": e["T"], "absf": abs(f) * 100, "depth": dep, "price": price})
        print(f"\n##### (B) RECORDER real books: +1 s -> +exit VWAP at the trade's size (touch/$2k/$10k/$30k reads), "
              f"depth cap = entry walk <= {a.slip_cap:g}% of mid (live DRIFT_SLIP_CAP)")
        _sizing_table(L, a, "RECORDER")
    print("\n  Read with care: a boost only changes anything when the cap or a shared settlement leaves room; at small "
          "equity one signal already takes all usable margin. Trust it only if H1 and H2 both improve.")
    return 0


def coin_fee_rec(v):
    return fundxv.FEES.get(v, 0.0006)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("xv")
    p.add_argument("--dir", default="/tmp/fx")
    p.add_argument("--venues", default=",".join(fundxv.VENUES))
    p.add_argument("--thr", type=float, default=0.5)
    p.add_argument("--groups", type=lambda s: [float(x) for x in s.split(",")], default=[0.5, 1.0])
    p.add_argument("--cap", type=float, default=1000)
    p.add_argument("--min-half-spread", type=float, default=0.0003)
    p.add_argument("--turn-cap", type=float, default=0.02)
    p = sp.add_parser("rec")
    p.add_argument("--live", default="/tmp/fl/live.jsonl")
    p.add_argument("--venues", default=",".join(fundxv.ACCOUNTS))
    p.add_argument("--thr", type=float, default=0.5)
    p.add_argument("--size", type=int, default=2000, choices=[2000, 10000, 30000])
    p = sp.add_parser("size")
    p.add_argument("--live", default="/tmp/fl/live.jsonl")
    p.add_argument("--thr", type=float, default=0.5)
    p.add_argument("--exit", type=int, default=900)
    p.add_argument("--min-iv", type=float, default=4)
    p.add_argument("--sizes", type=lambda x: [int(float(v)) for v in x.split(",")],
                   default=[500, 1000, 2000, 3000, 5000, 10000, 20000, 30000])
    p = sp.add_parser("sides")
    p.add_argument("--live", default="")
    p.add_argument("--dirs", default="")
    p.add_argument("--xv-dir", default="")
    p.add_argument("--thr", type=float, default=0.5)
    p.add_argument("--exit", type=int, default=900)
    p.add_argument("--size", type=float, default=1000)
    p.add_argument("--coin", default="", help="only this coin (substring, e.g. AAPL), each trade listed")
    p.add_argument("--by-coin", action="store_true", help="per-coin < 4 h vs >= 4 h shorts + trades/day (12-10)")
    p.add_argument("--flip-pos", action="store_true",
                   help="SHORT after positive funding too (instead of the long fade); --dirs rows re-scored approx")
    p = sp.add_parser("rules")
    p.add_argument("--live", default="")
    p.add_argument("--xv-dir", default="")
    p.add_argument("--venues", default="bybit,bitget,gate,mexc")
    p.add_argument("--side", default="short", choices=["short", "long", "both"])
    p.add_argument("--exit", type=int, default=900)
    p.add_argument("--size", type=float, default=1000)
    p.add_argument("--thrs", type=lambda x: [float(v) for v in x.split(",")], default=[0.3, 0.4, 0.5])
    p.add_argument("--stops", type=lambda x: [float(v) for v in x.split(",")], default=[0, 2, 3, 4, 6, 8])
    p.add_argument("--slip", type=float, default=0.002)
    p.add_argument("--bars-cache", default="/tmp/fl/hilo.json")
    p.add_argument("--coin-table", action="store_true", help="full per-coin table (n, win%%, mean, total $) for < 4 h groups (12-11)")
    p = sp.add_parser("predict")
    p.add_argument("--xv-dir", default="/tmp/fx")
    p.add_argument("--live", default="")
    p.add_argument("--venues", default="bybit,bitget,gate,mexc")
    p.add_argument("--side", default="short", choices=["short", "long", "both"])
    p.add_argument("--thr", type=float, default=0.5)
    p.add_argument("--exit", type=int, default=900)
    p.add_argument("--size", type=float, default=1000)
    p.add_argument("--coins", default="ZETA,IOTX")
    p.add_argument("--min-n", type=int, default=40)
    p.add_argument("--top", type=int, default=4)
    p = sp.add_parser("sizing")
    p.add_argument("--xv-dir", default="")
    p.add_argument("--live", default="")
    p.add_argument("--venues", default="bybit,bitget")
    p.add_argument("--side", default="short", choices=["short", "long", "both"])
    p.add_argument("--thr", type=float, default=0.5)
    p.add_argument("--min-iv", type=float, default=4)
    p.add_argument("--exit", type=int, default=900)
    p.add_argument("--cap", type=float, default=5000)
    p.add_argument("--lev", type=float, default=3)
    p.add_argument("--slip-cap", type=float, default=0.25)
    p.add_argument("--start-eqs", type=lambda x: [float(v) for v in x.split(",")], default=[1542, 5000, 15000])
    p.add_argument("--bthrs", type=lambda x: [float(v) for v in x.split(",")], default=[0.8, 1.0])
    p.add_argument("--mults", type=lambda x: [float(v) for v in x.split(",")], default=[1.5, 2, 3])
    p.add_argument("--cap-mult", action="store_true", help="also rows where the boosted trade's $ cap is x mult too")
    p = sp.add_parser("books")
    p.add_argument("--dirs", default="/data/drift_fade1,/data/drift_fade2,/data/drift_fade15,/data/drift_live")
    a = ap.parse_args(argv)
    return {"xv": cmd_xv, "rec": cmd_rec, "books": cmd_books, "size": cmd_size, "sides": cmd_sides, "rules": cmd_rules, "predict": cmd_predict, "sizing": cmd_sizing}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
