"""Funding-settlement drift screen (12-09, Jerome: "I noticed movement around funding settlement").

Idea: when a perp pays extreme funding, the paying side has a reason to close just before the settlement timestamp
(and reopen after), which may push price in the minutes before T and snap back after. Trade = one Bybit perp order,
fixed minute offsets around T. Read only, stdlib, reuses flush.py's 1m bars (DIR/bars/SYM.csv.gz) and books.json.

  python fundrift.py pull  --dir /tmp/ff --src http://OLD.vm.supermeme.internal:8000/   # copy flush.py, universe,
                                                       # books and bars from another helper serving its /tmp/ff
  python fundrift.py fund  --dir /tmp/ff --days 90            # Bybit funding history per universe coin -> funding.json
  python fundrift.py study --dir /tmp/ff > fundrift.txt        # paths + trade grid

Definitions. Settlement at T with rate f (per interval, as Bybit prints it; f > 0 = longs pay shorts).
  payer direction d = -sign(f)  (f > 0: longs pay, so longs closing = selling = price DOWN before T).
  price at offset m minutes = open of the 1m bar starting at T + m min (offset 0 = price at T).
Part 1 PATH: mean / median of d x (P(m) / P(-60) - 1) for m in -60..+60 by |f| bucket, vs a control path centred
  150 min earlier (a :30 mark, never a settlement) for the same events.
Part 2 GRID: entry e, exit x (minutes), side WITH d (ride the pre-settlement drift) or AGAINST d (fade / bounce);
  net = side x (P(x) / P(e) - 1) - 2 x cost + funding if held through T (e < 0 < x: the side receives -sign x f;
  WITH-d side RECEIVES funding). x == 0 counts as closed AT T, i.e. before the snapshot (optimistic; marked '@T').
  cost/side = flush.cost_side (fee 0.055% + half spread (floor 0.02%) + book walk at size min(cap, 2% of the
  hour's turnover before entry)). Day-block bootstrap 90% range, time halves, $/day at cap.
Part 3 WALK-FORWARD: rank cells on half 1 (min n), show half 2. Part 4 best cell in depth: |f| bucket, interval,
  sign of f, UTC hour, top coins, worst 10.
Caveats: 1m bars (the last seconds before T are inside the T-1 bar), one quiet-time book per coin, delisted perps
  missing, funding history and bars cover only coins >= $2M/day now (flush.py universe).
"""
import argparse
import json
import os
import statistics as stt
import sys
import time
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
flush = None  # imported lazily so `pull` can fetch flush.py first


def _flush():
    global flush
    if flush is None:
        import flush as f
        flush = f
    return flush

M = 60
OFFS = list(range(-60, 61))


def cmd_pull(a):
    import urllib.request
    os.makedirs(os.path.join(a.dir, "bars"), exist_ok=True)

    def get(rel):
        data = urllib.request.urlopen(a.src.rstrip("/") + "/" + rel, timeout=120).read()
        with open(os.path.join(a.dir, rel) + ".tmp", "wb") as f:
            f.write(data)
        os.replace(os.path.join(a.dir, rel) + ".tmp", os.path.join(a.dir, rel))
        return len(data)

    tot = sum(get(f) for f in ("flush.py", "universe.json", "books.json"))
    u = json.load(open(os.path.join(a.dir, "universe.json")))
    n = miss = 0
    for i, r in enumerate(u, 1):
        try:
            tot += get("bars/" + r["symbol"] + ".csv.gz")
            n += 1
        except Exception as e:
            miss += 1
            print(f"  miss {r['symbol']}: {e}", flush=True)
        if i % 25 == 0:
            print(f"  {i}/{len(u)} ({tot / 1e6:.0f} MB)", flush=True)
    print(f"pull done: {n} bar files, {miss} missing, {tot / 1e6:.0f} MB", flush=True)
    return 0


def cmd_fund(a):
    _flush()
    flush.RATE.gap = 1.0 / a.rps
    u = json.load(open(os.path.join(a.dir, "universe.json")))
    path = os.path.join(a.dir, "funding.json")
    out = json.load(open(path)) if os.path.exists(path) else {}
    t_start = int(time.time() - a.days * 86400) * 1000
    for i, r in enumerate(u, 1):
        s = r["symbol"]
        if s in out and not a.refresh:
            continue
        rows, end = {}, int(time.time() * 1000)
        for _ in range(40):
            res = flush.get("funding/history", {"category": "linear", "symbol": s, "startTime": t_start,
                                                "endTime": end, "limit": 200})
            lst = (res or {}).get("list") or []
            if not lst:
                break
            for x in lst:
                rows[int(x["fundingRateTimestamp"]) // 1000] = float(x["fundingRate"])
            first = min(int(x["fundingRateTimestamp"]) for x in lst)
            if len(lst) < 200 or first <= t_start:
                break
            end = first - 1
        out[s] = sorted(rows.items())
        if i % 20 == 0 or i == len(u):
            json.dump(out, open(path + ".tmp", "w"))
            os.replace(path + ".tmp", path)
            print(f"  {i}/{len(u)} {s} {len(rows)} settlements", flush=True)
    json.dump(out, open(path + ".tmp", "w"))
    os.replace(path + ".tmp", path)
    n = sum(len(v) for v in out.values())
    print(f"fund done: {len(out)} coins, {n} settlements -> {path}", flush=True)
    return 0


def interval_min(rows, i):
    if i > 0:
        return (rows[i][0] - rows[i - 1][0]) // M
    if len(rows) > 1:
        return (rows[1][0] - rows[0][0]) // M
    return 480


def load_events(a):
    """-> list of events {sym, T, f, iv, p: {offset: open}, c: {offset: open} (control), turn60, book}"""
    fund = json.load(open(os.path.join(a.dir, "funding.json")))
    books = json.load(open(os.path.join(a.dir, "books.json"))) if os.path.exists(os.path.join(a.dir, "books.json")) else {}
    lo = min(a.thr_list)
    evs = []
    for s, rows in fund.items():
        p = os.path.join(a.dir, "bars", s + ".csv.gz")
        if s == "BTCUSDT" or not os.path.exists(p):
            continue
        want = [(i, t, f) for i, (t, f) in enumerate(rows) if abs(f) * 100 >= lo]
        if not want:
            continue
        bars = flush.read_bars(p)
        op = {b[0]: b[1] for b in bars}
        tv = {b[0]: b[5] for b in bars}
        for i, t, f in want:
            pp = {m: op.get(t + m * M) for m in OFFS}
            if pp[-60] is None or pp[0] is None:
                continue
            cc = {m: op.get(t - 150 * M + m * M) for m in OFFS}
            turn60 = sum(tv.get(t - 60 * M + k * M, 0.0) for k in range(-60, 0)) / 60 * 60  # hour before T-60
            evs.append({"sym": s, "T": t, "f": f, "iv": interval_min(rows, i), "p": pp, "c": cc,
                        "turn60": turn60, "book": books.get(s)})
    evs.sort(key=lambda e: e["T"])
    return evs


def bucket(f):
    x = abs(f) * 100
    for lo, hi in ((0.1, 0.25), (0.25, 0.5), (0.5, 1.0), (1.0, 1e9)):
        if lo <= x < hi:
            return f"{lo:g}-{hi:g}%" if hi < 1e9 else f">={lo:g}%"
    return "<0.1%"


def path_table(evs, key):
    out = {}
    for m in (-60, -30, -15, -10, -5, -3, -2, -1, 0, 1, 2, 3, 5, 10, 15, 30, 60):
        v = []
        for e in evs:
            d = -1 if e["f"] > 0 else 1
            a0, am = e[key].get(-60), e[key].get(m)
            if a0 and am:
                v.append(d * (am / a0 - 1))
        out[m] = (stt.mean(v) if v else None, stt.median(v) if v else None, len(v))
    return out


def trade(e, ent, ext, side, cap, a):
    """side +1 = WITH payer direction d, -1 = AGAINST. -> dict or None"""
    pe, px = e["p"].get(ent), e["p"].get(ext)
    if not pe or not px:
        return None
    d = -1 if e["f"] > 0 else 1
    long_ = d * side  # +1 long, -1 short
    size = min(cap, a.turn_cap * e["turn60"]) if e["turn60"] > 0 else 0
    if size < 100:
        return None
    c = flush.cost_side(size, e["turn60"], e["book"], a, side=long_)
    net = long_ * (px / pe - 1) - 2 * c
    if ent < 0 < ext:
        net += -long_ * e["f"]  # long pays f when f > 0
    t_in = e["T"] + ent * M
    return {"t": t_in, "t_out": e["T"] + ext * M, "net": net, "usd": net * size, "sym": e["sym"], "f": e["f"],
            "iv": e["iv"], "size": size}


def cmd_study(a):
    _flush()
    a.thr_list = [float(x) for x in a.thr.split(",")]
    ca = SimpleNamespace(fee=a.fee, min_half_spread=a.min_half_spread, book_mult=a.book_mult)
    ca.turn_cap = a.turn_cap
    evs = load_events(a)
    if not evs:
        print("no events (run fund first?)")
        return 1
    t0, t1 = evs[0]["T"], evs[-1]["T"]
    days = max((t1 - t0) / 86400, 1)
    mid = t0 + (t1 - t0) / 2
    print(f"FUNDING-SETTLEMENT DRIFT: {len(evs)} settlements with |f| >= {min(a.thr_list)}% on "
          f"{len({e['sym'] for e in evs})} coins, {time.strftime('%Y-%m-%d', time.gmtime(t0))} .. "
          f"{time.strftime('%Y-%m-%d', time.gmtime(t1))} ({days:.0f} d)")
    for th in a.thr_list:
        sub = [e for e in evs if abs(e["f"]) * 100 >= th]
        ivs = {}
        for e in sub:
            ivs[e["iv"]] = ivs.get(e["iv"], 0) + 1
        print(f"  |f| >= {th:g}%: {len(sub)} events ({len(sub) / days:.1f}/d), f>0 {sum(1 for e in sub if e['f'] > 0)}, "
              f"intervals {dict(sorted(ivs.items()))} min")

    print("\n=== PART 1: payer-direction path d x (P(m)/P(-60) - 1), % (d = -sign f: + means price moved the way "
          "payers closing would push it) ===")
    groups = [(f"|f| >= {th:g}%", [e for e in evs if abs(e['f']) * 100 >= th]) for th in a.thr_list]
    groups += [(f"bucket {b}", [e for e in evs if bucket(e['f']) == b]) for b in ("0.1-0.25%", "0.25-0.5%", "0.5-1%", ">=1%")]
    for name, sub in groups:
        if len(sub) < 5:
            continue
        ev, ct = path_table(sub, "p"), path_table(sub, "c")
        print(f"\n{name} (n {len(sub)})   offset: event mean / median  | control mean")
        print("  " + "  ".join(f"{m:+d}m {ev[m][0]*100:+.2f}/{ev[m][1]*100:+.2f}|{(ct[m][0] or 0)*100:+.2f}"
                               for m in ev if ev[m][0] is not None))

    ents = [int(x) for x in a.entries.split(",")]
    exts = [int(x) for x in a.exits.split(",")]
    cells = []
    for th in a.thr_list:
        sub = [e for e in evs if abs(e["f"]) * 100 >= th]
        for ent in ents:
            for ext in exts:
                if ext <= ent:
                    continue
                for side in (1, -1):
                    rs = [r for r in (trade(e, ent, ext, side, a.cap, ca) for e in sub) if r]
                    if len(rs) < a.min_n:
                        continue
                    h1 = [r for r in rs if r["t"] < mid]
                    h2 = [r for r in rs if r["t"] >= mid]
                    s = flush.summary(rs, days)
                    cells.append({"th": th, "ent": ent, "ext": ext, "side": side, "s": s, "rs": rs,
                                  "h1": flush.summary(h1, days / 2), "h2": flush.summary(h2, days / 2)})

    def lab(c):
        sd = "WITH " if c["side"] > 0 else "AGNST"
        hold = "thru T" if c["ent"] < 0 < c["ext"] else ("@T" if c["ext"] == 0 else "")
        return f"|f|>={c['th']:<4g} {sd} {c['ent']:+4d}->{c['ext']:+4d} {hold:<6}"

    def half(h):
        return f"{h['mean']*100:+6.2f}%" if h else "   n/a "

    print(f"\n=== PART 2: trade grid at cap ${a.cap:,.0f} (top {a.top} by 90% low end; WITH = ride the payers' close, "
          f"AGNST = fade it; 'thru T' includes funding) ===")
    for c in sorted(cells, key=lambda c: -(c["s"]["lo"] if c["s"]["lo"] is not None else -9))[:a.top]:
        print(f"  {lab(c)} {flush.fmt(c['s'])} H1 {half(c['h1'])} H2 {half(c['h2'])} ${c['s']['usd_d']:7.0f}/d")

    print("\n=== PART 3: walk-forward: top 10 ranked on half 1 mean (n >= min-n in half 1), shown on half 2 ===")
    wf = [c for c in cells if c["h1"] and c["h1"]["n"] >= a.min_n // 2]
    for c in sorted(wf, key=lambda c: -c["h1"]["mean"])[:10]:
        h2 = c["h2"]
        print(f"  {lab(c)} H1 {flush.fmt(c['h1'])}  ->  H2 "
              + (f"n {h2['n']} mean {h2['mean']*100:+.2f}% win {h2['win']*100:.0f}% ${h2['usd_d']:.0f}/d" if h2 else "n 0"))

    good = [c for c in cells if c["s"]["lo"] is not None and c["s"]["lo"] > 0 and c["h1"] and c["h2"]
            and c["h1"]["mean"] > 0 and c["h2"]["mean"] > 0]
    print(f"\n=== PART 4: cells with 90% low end > 0 AND both halves > 0: {len(good)} ===")
    if not good:
        best = max(cells, key=lambda c: c["s"]["mean"]) if cells else None
        print("  none pass. " + (f"Best mean cell shown for reference: {lab(best)}" if best else ""))
        if not best:
            return 0
    else:
        best = max(good, key=lambda c: c["s"]["usd_d"])
        print(f"  best by $/day: {lab(best)} {flush.fmt(best['s'])} ${best['s']['usd_d']:.0f}/d")
    rs = best["rs"]
    for name, key in (("|f| bucket", lambda r: bucket(r["f"])), ("interval min", lambda r: r["iv"]),
                      ("sign f", lambda r: "f>0 (longs pay)" if r["f"] > 0 else "f<0 (shorts pay)"),
                      ("UTC hour of T", lambda r: time.gmtime(r["t_out"] - (best["ext"]) * M).tm_hour)):
        grp = {}
        for r in rs:
            grp.setdefault(key(r), []).append(r)
        print(f"  by {name}:")
        for k in sorted(grp, key=str):
            print(f"    {str(k):<18} {flush.fmt(flush.summary(grp[k], days))}")
    for cap in (2000, 10000, 30000):
        rc = [r for r in (trade(e, best["ent"], best["ext"], best["side"], cap, ca)
                          for e in evs if abs(e["f"]) * 100 >= best["th"]) if r]
        s = flush.summary(rc, days)
        pk, p95 = flush.conc(rc)
        print(f"  cap ${cap:>6,}: {flush.fmt(s)} ${s['usd_d']:.0f}/d, open positions peak {pk} p95 {p95}")
    by = {}
    for r in rs:
        by.setdefault(r["sym"], []).append(r["usd"])
    top = sorted(by.items(), key=lambda kv: -abs(sum(kv[1])))[:8]
    print("  top coins by |$|: " + ", ".join(f"{k} {len(v)}x ${sum(v):+,.0f}" for k, v in top))
    print("  worst 10:")
    for r in sorted(rs, key=lambda r: r["net"])[:10]:
        print(f"    {time.strftime('%m-%d %H:%M', time.gmtime(r['t']))} {r['sym']:<16} f {r['f']*100:+.3f}% "
              f"iv {r['iv']}m net {r['net']*100:+.2f}%")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("pull")
    p.add_argument("--dir", default="/tmp/ff")
    p.add_argument("--src", required=True)
    p = sp.add_parser("fund")
    p.add_argument("--dir", default="/tmp/ff")
    p.add_argument("--days", type=float, default=90)
    p.add_argument("--rps", type=float, default=3)
    p.add_argument("--refresh", action="store_true")
    p = sp.add_parser("study")
    p.add_argument("--dir", default="/tmp/ff")
    p.add_argument("--thr", default="0.1,0.25,0.5,1")
    p.add_argument("--entries", default="-60,-30,-15,-10,-5,-3,-2,-1,0,1,2,5")
    p.add_argument("--exits", default="-5,-2,-1,0,1,2,5,10,15,30,60")
    p.add_argument("--cap", type=float, default=10000)
    p.add_argument("--fee", type=float, default=0.00055)
    p.add_argument("--min-half-spread", type=float, default=0.0002)
    p.add_argument("--book-mult", type=float, default=1.0)
    p.add_argument("--turn-cap", type=float, default=0.02)
    p.add_argument("--min-n", type=int, default=30)
    p.add_argument("--top", type=int, default=40)
    a = ap.parse_args(argv)
    return {"pull": cmd_pull, "fund": cmd_fund, "study": cmd_study}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
