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
    p = sp.add_parser("books")
    p.add_argument("--dirs", default="/data/drift_fade1,/data/drift_fade2,/data/drift_fade15,/data/drift_live")
    a = ap.parse_args(argv)
    return {"xv": cmd_xv, "rec": cmd_rec, "books": cmd_books, "size": cmd_size, "sides": cmd_sides}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
