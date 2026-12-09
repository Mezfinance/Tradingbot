"""Funding drift, second-level check on real trades (12-09, after fundrift.txt).

fundrift.txt found that on extreme-funding Bybit perps (|f| >= 0.5-1%, almost all f < 0 = shorts pay) price rises
into the settlement T and drops right after it; fading at the T bar's open (= the FIRST trade after T) and covering
1-60 min later made +0.5..+1.3% a trade. A real order can't go in before T (a short held through T pays |f|), so the
question is how much of the drop is left one, two, five seconds after T. This pulls Bybit's public trade archive
(public.bybit.com/trading/SYM/SYMYYYY-MM-DD.csv.gz, one file per coin-day) for every event and prices the fade at
real second offsets. Read only, stdlib; needs fundrift's DIR (funding.json, bars/, books.json, flush.py).

  python fundticks.py probe --sym EVAAUSDT --date 2026-12-05       # header, first rows, row count, time order
  python fundticks.py fetch --dir /tmp/ff --thr 0.5                # -> DIR/ticks.json (resumable, per event)
  python fundticks.py report --dir /tmp/ff > fundticks.txt

Per event: pre = last trade before T; first = first trade at/after T (= the 1m bar open fundrift traded) and its
delay; P(k) = last trade at or before T+k s (k >= 1); taker sell/buy USD in the first 2/5/30/60 s vs the per-second
rate in T-120..T-60. Trade = fade the payers' direction (short when f < 0), enter at 'first' or T+1/2/5/10/30 s,
cover at T+60..3600 s, net of 2 x flush.cost_side at min(cap, 2% of the hour's turnover). Last-trade prices, so
a fill sits up to a half spread off (cost_side charges the half spread).
"""
import argparse
import csv
import gzip
import io
import json
import os
import statistics as stt
import sys
import time
import urllib.request
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fundrift  # noqa: E402

ARCH = "https://public.bybit.com/trading"
KS = [1, 2, 3, 5, 10, 20, 30, 60, 120, 300, 600, 900, 1800, 3600]
ENTS = ["first", 1, 2, 5, 10, 30]
EXTS = [60, 120, 300, 600, 900, 3600]
FLOWS = [2, 5, 30, 60]
PRE, POST = 120, 3600
M = 60


def day(t):
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def open_day(sym, d, timeout=120):
    url = f"{ARCH}/{sym}/{sym}{d}.csv.gz"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    r = urllib.request.urlopen(req, timeout=timeout)
    return io.TextIOWrapper(gzip.GzipFile(fileobj=r), encoding="utf-8", newline="")


def rows_of(f):
    """yield (ts_seconds float, side +1 buy / -1 sell, price, usd) from a Bybit archive csv."""
    rd = csv.reader(f)
    head = [h.strip().lower() for h in next(rd)]
    it, isd, ip, isz = head.index("timestamp"), head.index("side"), head.index("price"), head.index("size")
    ifn = head.index("foreignnotional") if "foreignnotional" in head else None
    for row in rd:
        try:
            ts = float(row[it])
            if ts > 1e11:  # milliseconds
                ts /= 1000.0
            p = float(row[ip])
            usd = float(row[ifn]) if ifn is not None and row[ifn] else p * float(row[isz])
            yield ts, (1 if row[isd].strip().lower().startswith("b") else -1), p, usd
        except (ValueError, IndexError):
            continue


def cmd_probe(a):
    f = open_day(a.sym, a.date)
    raw = f.readline()
    print("header:", raw.strip())
    f2 = open_day(a.sym, a.date)
    n, first, last, back = 0, None, None, 0
    prev = None
    for ts, sd, p, usd in rows_of(f2):
        if n < 3:
            print(f"  row {n}: ts {ts:.3f} ({time.strftime('%H:%M:%S', time.gmtime(ts))}) side {sd:+d} px {p} usd {usd:.2f}")
        if prev is not None and ts < prev:
            back += 1
        prev = ts
        first = ts if first is None else first
        last = ts
        n += 1
    print(f"rows {n}, first {time.strftime('%H:%M:%S', time.gmtime(first or 0))} last "
          f"{time.strftime('%H:%M:%S', time.gmtime(last or 0))}, out-of-order steps {back}")
    print("probe ok" if n else "probe EMPTY")
    return 0


def summarise(T, tr):
    """tr = list of (ts, side, price, usd) within [T-PRE, T+POST] -> event dict or None"""
    tr.sort(key=lambda x: x[0])
    before = [x for x in tr if x[0] < T]
    after = [x for x in tr if x[0] >= T]
    if not before or not after:
        return None
    pre = before[-1][2]
    first = after[0]
    out = {"pre": pre, "first": first[2], "delay_ms": round((first[0] - T) * 1000), "P": {}, "sell": {}, "buy": {}}
    j, last = 0, pre
    for k in KS:
        while j < len(after) and after[j][0] <= T + k:
            last = after[j][2]
            j += 1
        out["P"][str(k)] = last
    for w in FLOWS:
        out["sell"][str(w)] = round(sum(x[3] for x in after if x[0] <= T + w and x[1] < 0))
        out["buy"][str(w)] = round(sum(x[3] for x in after if x[0] <= T + w and x[1] > 0))
    base = [x for x in before if T - 120 <= x[0] < T - 60]
    out["base_sell_ps"] = round(sum(x[3] for x in base if x[1] < 0) / 60, 1)
    out["base_buy_ps"] = round(sum(x[3] for x in base if x[1] > 0) / 60, 1)
    out["n_after_60"] = sum(1 for x in after if x[0] <= T + 60)
    return out


def cmd_fetch(a):
    fund = json.load(open(os.path.join(a.dir, "funding.json")))
    path = os.path.join(a.dir, "ticks.json")
    have = json.load(open(path)) if os.path.exists(path) else {}
    evs = [(s, t, f) for s, rows in fund.items() if s != "BTCUSDT" for t, f in rows if abs(f) * 100 >= a.thr]
    files = {}
    for s, t, f in evs:
        if f"{s}|{t}" in have:
            continue
        for d in {day(t - PRE), day(t + POST)}:
            files.setdefault((s, d), []).append(t)
    print(f"fetch: {len(evs)} events |f| >= {a.thr}%, {len(evs) - sum(1 for s, t, f in evs if f'{s}|{t}' not in have)} "
          f"done, {len(files)} coin-day files to read", flush=True)
    # read every file once; keep window trades per event (an event may span two files)
    win = {}
    need_files = {}
    for (s, d), ts in files.items():
        for t in ts:
            need_files.setdefault((s, t), set()).add(d)
    done_files = {}
    t0 = time.time()
    for i, ((s, d), ts) in enumerate(sorted(files.items()), 1):
        got = 0
        try:
            for x in rows_of(open_day(s, d)):
                for t in ts:
                    if t - PRE <= x[0] <= t + POST:
                        win.setdefault((s, t), []).append(x)
                        got += 1
            ok = True
        except Exception as e:
            ok = False
            print(f"  miss {s} {d}: {str(e)[:80]}", flush=True)
        for t in ts:
            done_files.setdefault((s, t), set()).add(d) if ok else None
            if need_files[(s, t)] <= done_files.get((s, t), set()):
                ev = summarise(t, win.pop((s, t), []))
                have[f"{s}|{t}"] = ev or {"empty": True}
        if i % 10 == 0 or i == len(files):
            json.dump(have, open(path + ".tmp", "w"))
            os.replace(path + ".tmp", path)
            print(f"  {i}/{len(files)} files, {len(have)} events saved, {time.time() - t0:.0f}s", flush=True)
        time.sleep(1.0 / a.rps)
    json.dump(have, open(path + ".tmp", "w"))
    os.replace(path + ".tmp", path)
    ok = sum(1 for v in have.values() if not v.get("empty"))
    print(f"fetch done: {len(have)} events, {ok} with trades -> {path}", flush=True)
    return 0


def pct(x):
    return f"{x * 100:+.2f}" if x is not None else "  n/a"


def cmd_report(a):
    fundrift._flush()
    flush = fundrift.flush
    ticks = json.load(open(os.path.join(a.dir, "ticks.json")))
    ca = SimpleNamespace(fee=a.fee, min_half_spread=a.min_half_spread, book_mult=a.book_mult, turn_cap=a.turn_cap)
    a.thr_list = [a.thr]
    evs = fundrift.load_events(a)  # bars-based: turn60, book, bar opens
    rows = []
    miss = 0
    for e in evs:
        tk = ticks.get(f"{e['sym']}|{e['T']}")
        if not tk or tk.get("empty"):
            miss += 1
            continue
        e["tk"] = tk
        rows.append(e)
    if not rows:
        print("no events with ticks (run fetch first?)")
        return 1
    t0, t1 = rows[0]["T"], rows[-1]["T"]
    days = max((t1 - t0) / 86400, 1)
    mid = t0 + (t1 - t0) / 2
    print(f"FUNDING DRIFT ON REAL TRADES: {len(rows)} settlements |f| >= {a.thr}% with archive trades "
          f"({miss} without), {len({e['sym'] for e in rows})} coins, {day(t0)} .. {day(t1)}")
    match = [abs(e["tk"]["first"] / e["p"][0] - 1) < 0.001 for e in rows if e["p"].get(0)]
    dl = sorted(e["tk"]["delay_ms"] for e in rows)
    print(f"  check: first trade after T = 1m bar open within 0.1% for {sum(match)}/{len(match)} events; "
          f"first-trade delay ms median {dl[len(dl) // 2]}, p90 {dl[int(0.9 * len(dl))]}")

    def px(e, k):
        tk = e["tk"]
        return tk["first"] if k == "first" else (tk["pre"] if k == 0 else tk["P"].get(str(k)))

    groups = [(f"|f| >= {th:g}%", [e for e in rows if abs(e["f"]) * 100 >= th]) for th in a.groups]
    print("\n=== A: payer-direction path from the last trade before T, % (d = -sign f; + = toward the payers' close) ===")
    for name, sub in groups:
        if len(sub) < 5:
            continue
        cells = []
        for k in ["first"] + KS:
            v = []
            for e in sub:
                d = -1 if e["f"] > 0 else 1
                p = px(e, k)
                if p:
                    v.append(d * (p / e["tk"]["pre"] - 1))
            if v:
                lab = "1st" if k == "first" else f"{k}s"
                cells.append(f"{lab} {pct(stt.mean(v))}/{pct(stt.median(v))}")
        print(f"\n{name} (n {len(sub)})  offset mean/median")
        print("  " + "  ".join(cells))
        sh = {}
        for e in sub:
            d = -1 if e["f"] > 0 else 1
            tot = d * (px(e, 60) / e["tk"]["pre"] - 1)
            if tot < -0.002:
                for k in ("first", 1, 2, 5, 10, 30):
                    sh.setdefault(k, []).append(d * (px(e, k) / e["tk"]["pre"] - 1) / tot)
        if sh:
            print(f"  share of the T..T+60s drop already done (events with drop > 0.2%, n {len(sh['first'])}): "
                  + "  ".join(f"{'1st' if k == 'first' else str(k) + 's'} {stt.median(v) * 100:.0f}%"
                              for k, v in sh.items()))

    def trade(e, ent, ext, cap):
        pe, px_ = px(e, ent), px(e, ext)
        if not pe or not px_:
            return None
        d = -1 if e["f"] > 0 else 1
        long_ = -d  # fade
        size = min(cap, a.turn_cap * e["turn60"]) if e["turn60"] > 0 else 0
        if size < 100:
            return None
        c = flush.cost_side(size, e["turn60"], e["book"], ca, side=long_)
        net = long_ * (px_ / pe - 1) - 2 * c
        t_in = e["T"] + (0 if ent == "first" else ent)
        return {"t": t_in, "t_out": e["T"] + ext, "net": net, "usd": net * size, "sym": e["sym"], "f": e["f"],
                "size": size}

    print(f"\n=== B: fade grid at cap ${a.cap:,.0f} (short when f < 0), entry after T x cover; 'first' = what the "
          f"1m backtest assumed ===")
    cells = []
    for name, sub in groups:
        for ent in ENTS:
            for ext in EXTS:
                rs = [r for r in (trade(e, ent, ext, a.cap) for e in sub) if r]
                if len(rs) < 10:
                    continue
                h1 = flush.summary([r for r in rs if r["t"] < mid], days / 2)
                h2 = flush.summary([r for r in rs if r["t"] >= mid], days / 2)
                s = flush.summary(rs, days)
                cells.append((name, ent, ext, s, h1, h2, rs))
                hh = lambda h: f"{h['mean'] * 100:+6.2f}%" if h else "   n/a "
                el = "first" if ent == "first" else f"+{ent}s"
                print(f"  {name:<12} in {el:>5} out +{ext:>4}s {flush.fmt(s)} H1 {hh(h1)} H2 {hh(h2)} "
                      f"${s['usd_d']:6.0f}/d")
            print()

    print("=== C: robustness of the best cells by 90% low end, entries +1s or later only ===")
    real = [c for c in cells if c[1] != "first" and c[3]["lo"] is not None]
    for name, ent, ext, s, h1, h2, rs in sorted(real, key=lambda c: -c[3]["lo"])[:4]:
        by = {}
        for r in rs:
            by.setdefault(r["sym"], []).append(r)
        loo = []
        for sym in by:
            rest = [r for r in rs if r["sym"] != sym]
            if rest:
                loo.append((stt.mean(r["net"] for r in rest), sym))
        top2 = [k for k, _ in sorted(by.items(), key=lambda kv: -sum(r["usd"] for r in kv[1]))[:3]]
        ex2 = [r for r in rs if r["sym"] not in top2]
        s2 = flush.summary(ex2, days)
        lo_m, lo_s = min(loo) if loo else (None, "")
        print(f"  {name} in +{ent}s out +{ext}s: {flush.fmt(s)} ${s['usd_d']:.0f}/d")
        print(f"     leave-one-coin-out worst mean {pct(lo_m)}% (without {lo_s}); without top-3 by $ "
              f"({', '.join(top2)}): {flush.fmt(s2)} ${s2['usd_d'] if s2 else 0:.0f}/d")
        print("     coins: " + ", ".join(f"{k} {len(v)}x ${sum(r['usd'] for r in v):+,.0f}"
                                         for k, v in sorted(by.items(), key=lambda kv: -abs(sum(r['usd'] for r in kv[1])))[:8]))
        for cap in (2000, 10000, 30000):
            rc = [r for r in (trade(e, ent, ext, cap) for e in rows if abs(e["f"]) * 100 >= float(name.split(">=")[1].strip(" %")))
                  if r]
            sc = flush.summary(rc, days)
            print(f"     cap ${cap:>6,}: {flush.fmt(sc)} ${sc['usd_d']:.0f}/d")
        print("     worst 5: " + "; ".join(f"{time.strftime('%m-%d %H:%M', time.gmtime(r['t']))} {r['sym']} "
                                          f"{r['net'] * 100:+.1f}%" for r in sorted(rs, key=lambda r: r['net'])[:5]))

    def combo(e, pre_min, k, ext, cap):
        """leg 1: ride the payers' direction from the 1m bar open at T-pre_min, held THROUGH the snapshot (receives
        funding), closed at tick price T+k; leg 2: flip to the fade at the same price, cover at T+ext."""
        pe, pk, px_ = e["p"].get(-pre_min), px(e, k), px(e, ext)
        if not pe or not pk or not px_:
            return None
        d = -1 if e["f"] > 0 else 1
        size = min(cap, a.turn_cap * e["turn60"]) if e["turn60"] > 0 else 0
        if size < 100:
            return None
        c_w = flush.cost_side(size, e["turn60"], e["book"], ca, side=d)
        c_a = flush.cost_side(size, e["turn60"], e["book"], ca, side=-d)
        leg1 = d * (pk / pe - 1) - d * e["f"] - 2 * c_w  # WITH side receives |f| (d = -sign f)
        leg2 = -d * (px_ / pk - 1) - 2 * c_a
        t_in = e["T"] - pre_min * M
        base = {"t": t_in, "t_out": e["T"] + ext, "sym": e["sym"], "f": e["f"], "size": size}
        return ({**base, "net": leg1, "usd": leg1 * size}, {**base, "t": e["T"], "net": leg2, "usd": leg2 * size},
                {**base, "net": leg1 + leg2, "usd": (leg1 + leg2) * size})

    print(f"\n=== E: BOTH WAYS (Jerome): ride the payers' direction into T from a 1m bar open, hold through the "
          f"snapshot (collects funding), close at T+k on real trades, flip to the fade, cover at T+x; 4 x cost ===")
    best = []
    for name, sub in groups:
        for pre_min in (60, 30, 15, 5):
            for k in (1, 2, 5):
                for ext in (60, 120, 300):
                    trip = [c for c in (combo(e, pre_min, k, ext, a.cap) for e in sub) if c]
                    if len(trip) < 10:
                        continue
                    l1, l2, cb = (flush.summary([c[i] for c in trip], days) for i in range(3))
                    h1 = flush.summary([c[2] for c in trip if c[2]["t"] < mid], days / 2)
                    h2 = flush.summary([c[2] for c in trip if c[2]["t"] >= mid], days / 2)
                    hh = lambda h: f"{h['mean'] * 100:+6.2f}%" if h else "   n/a "
                    print(f"  {name:<12} in T-{pre_min:>2}m flip T+{k}s out T+{ext:>3}s  BOTH {flush.fmt(cb)} H1 {hh(h1)} "
                          f"H2 {hh(h2)} ${cb['usd_d']:6.0f}/d | leg1 (into T + funding) mean {l1['mean'] * 100:+.2f}% "
                          f"med {l1['med'] * 100:+.2f}% win {l1['win'] * 100:.0f}% lo {pct(l1['lo'])} | leg2 mean "
                          f"{l2['mean'] * 100:+.2f}% win {l2['win'] * 100:.0f}%")
                    best.append((cb["lo"] if cb["lo"] is not None else -9, name, pre_min, k, ext, trip))
        print()
    if best:
        lo, name, pre_min, k, ext, trip = max(best, key=lambda b: b[0])
        print(f"  best BOTH by 90% low end: {name} in T-{pre_min}m flip T+{k}s out T+{ext}s; worst 5 round trips: "
              + "; ".join(f"{time.strftime('%m-%d %H:%M', time.gmtime(c[2]['t']))} {c[2]['sym']} leg1 "
                          f"{c[0]['net'] * 100:+.1f}% leg2 {c[1]['net'] * 100:+.1f}%"
                          for c in sorted(trip, key=lambda c: c[2]['net'])[:5]))
        by = {}
        for c in trip:
            by.setdefault(c[2]["sym"], 0.0)
            by[c[2]["sym"]] += c[2]["usd"]
        print("  coins: " + ", ".join(f"{s} ${v:+,.0f}" for s, v in sorted(by.items(), key=lambda kv: -abs(kv[1]))[:8]))
        top3 = [s_ for s_, _ in sorted(by.items(), key=lambda kv: -kv[1])[:3]]
        ex = flush.summary([c[2] for c in trip if c[2]["sym"] not in top3], days)
        loo = min(((stt.mean(c[2]["net"] for c in trip if c[2]["sym"] != s_), s_) for s_ in by if len(by) > 1),
                  default=(None, ""))
        print(f"  without top-3 by $ ({', '.join(top3)}): {flush.fmt(ex)} ${ex['usd_d'] if ex else 0:.0f}/d; "
              f"leave-one-coin-out worst mean {pct(loo[0])}% (without {loo[1]})")

    print("\n=== D: taker flow after T (USD, median over events) vs the per-second rate in T-120..T-60 ===")
    for name, sub in groups:
        if len(sub) < 5:
            continue
        line = []
        for w in FLOWS:
            sv = sorted(e["tk"]["sell"][str(w)] for e in sub)
            bv = sorted(e["tk"]["buy"][str(w)] for e in sub)
            bs = sorted(e["tk"]["base_sell_ps"] * w for e in sub)
            line.append(f"{w}s sell ${sv[len(sv) // 2]:,.0f} (base ${bs[len(bs) // 2]:,.0f}) buy ${bv[len(bv) // 2]:,.0f}")
        print(f"  {name} (n {len(sub)}): " + " | ".join(line))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("probe")
    p.add_argument("--sym", default="EVAAUSDT")
    p.add_argument("--date", default="2026-12-05")
    p = sp.add_parser("fetch")
    p.add_argument("--dir", default="/tmp/ff")
    p.add_argument("--thr", type=float, default=0.5)
    p.add_argument("--rps", type=float, default=2)
    p = sp.add_parser("report")
    p.add_argument("--dir", default="/tmp/ff")
    p.add_argument("--thr", type=float, default=0.5)
    p.add_argument("--groups", type=lambda s: [float(x) for x in s.split(",")], default=[0.5, 1.0])
    p.add_argument("--cap", type=float, default=10000)
    p.add_argument("--fee", type=float, default=0.00055)
    p.add_argument("--min-half-spread", type=float, default=0.0002)
    p.add_argument("--book-mult", type=float, default=1.0)
    p.add_argument("--turn-cap", type=float, default=0.02)
    a = ap.parse_args(argv)
    return {"probe": cmd_probe, "fetch": cmd_fetch, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
