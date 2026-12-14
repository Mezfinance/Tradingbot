"""Hold the funding payer's side for hours (12-09, Jerome after the ZETA plain-short check: "would we have had a
signal to short it all this time and is there a reliable edge there? If what we're trading on is repeatable, it's
preferable").

Rule: when a perp SETTLES funding <= -thr (shorts pay longs, i.e. the perp trades under spot and is crowded
short) we SHORT it right after that settlement (T bar open = first trade after T, ~"+1 s") and hold 4 / 12 / 24 h,
or until funding normalises ('until' = first later settlement with |f| < thr/2, 24 h cap). While short we PAY every
negative settlement (|f| x notional at the settlement mark). Mirror: LONG after f >= +thr (also paying). Stops 8% /
15% / none, checked on 1m bar opens (wicks unseen: optimistic; a real stop fills worse). One position per
venue+coin at a time (a held coin's later settlements are skipped). Cost/side = venue taker fee + 0.03% half
spread + 0.10 sqrt(size / day turnover), size $1k per trade.

Reads the events (venue, coin, T, f, hour turnover) and the funding history from fundxv.py's DIR/xv_<venue>.json
(no refetch), and fetches 1m bars T-2m .. T+24h+2m (merged per coin, 200-min chunks, resumable) into
DIR/xh_<venue>.json, plus Bybit BTCUSDT 1m over the whole span for a BTC-hedged column (is it just alt beta in a
falling market?).

  python fundhold.py fetch --dir /tmp/fx                 # threads per venue; prints progress; resumable
  python fundhold.py study --dir /tmp/fx > fundhold.txt  # needs flush.py in --dir (as fundxv study)
  python fundhold.py bracket --dir /tmp/fx > bracket.txt  # 12-14: LONG after f <= -0.5% (1 h coins -0.3%), TP 8 / SL 4
  python fundhold.py bracket --grid --dir /tmp/fx > grid.txt  # 12-14: TP 4..15 x SL 2..8 x cap 4/24 h, ranked
  python fundhold.py recfetch --dir D --live URL --books a/trades.jsonl,b/trades.jsonl  # 12-14 live-measured set
  python fundhold.py bracket --grid --rec --dir D > recgrid.txt   # same grid on the live-measured settlements

Report per side x |f| bar (0.5 / 1 / 2%) x hold x stop, for Jerome's accounts and all venues: n, /d, mean, median,
win, 90% day-block range, halves, $/d at $1k, price vs funding parts, BTC-hedged mean, worst adverse 1m open;
ROBUSTNESS (ex-top-3/5 coins, halves, worst leave-one-coin-out); worst 10 trades and top coins of the main cells.
"""
import argparse
import bisect
import io
import json
import os
import statistics as stt
import sys
import threading
import time
from array import array
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fundxv as X  # noqa: E402

M = 60
HOLDS = [("4h", 4 * 3600), ("12h", 12 * 3600), ("24h", 24 * 3600), ("until", 24 * 3600)]
STOPS = [0.08, 0.15, None]
MAXH = 24 * 3600
CHUNK = 200 * M
BTC = ("bybit", "BTCUSDT")


def merge(wins):
    out = []
    for a, b in sorted(wins):
        if out and a <= out[-1][1] + M:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def events_of(st, thr):
    return [(s, t, f) for s, rows in st["funding"].items() for t, f in rows if abs(f) * 100 >= thr]


def fetch_bars(A, s, a, b, got):
    """1m opens a..b in CHUNK pieces into got {minute: open}."""
    t = a
    while t <= b:
        e = min(t + CHUNK - M, b)
        for r in A.bars(s, t, e) or []:
            if r[1]:
                got[int(r[0]) // M * M] = r[1]
        t = e + M


def pack(got):
    """{minute: open} -> segments [[t0, [o, o, None, ...]], ...] (compact JSON)."""
    segs = []
    for t in sorted(got):
        if segs and t - segs[-1][0] <= (len(segs[-1][1]) + 30) * M:
            seg = segs[-1]
            while seg[0] + len(seg[1]) * M < t:
                seg[1].append(None)
            seg[1].append(got[t])
        else:
            segs.append([t, [got[t]]])
    return segs


def unpack(segs):
    out = {}
    for t0, ops in segs:
        for i, o in enumerate(ops):
            if o:
                out[t0 + i * M] = o
    return out


def fetch_venue(v, a):
    src = os.path.join(a.dir, f"xv_{v}.json")
    if not os.path.exists(src):
        print(f"{v}: no {src} (run fundxv fetch first)", flush=True)
        return
    st = json.load(open(src))
    path = os.path.join(a.dir, f"xh_{v}.json")
    out = json.load(open(path)) if os.path.exists(path) else {"bars": {}, "done": {}}
    A = X.ADAPT[v]()
    if v == "gate":
        A.universe()  # quanto multipliers for the archive
    by = {}
    for s, t, f in events_of(st, a.thr):
        by.setdefault(s, []).append((t - 2 * M, t + MAXH + 2 * M))
    now = time.time()

    def save():
        json.dump(out, open(path + ".tmp", "w"))
        os.replace(path + ".tmp", path)

    syms = sorted(by)
    print(f"  {v}: {sum(len(x) for x in by.values())} settlements |f| >= {a.thr}% on {len(syms)} coins", flush=True)
    for i, s in enumerate(syms, 1):
        wins = [[x, min(y, int(now) - M)] for x, y in merge(by[s]) if x < now]
        key = json.dumps(wins)
        if out["done"].get(s) == key:
            continue
        got = unpack(out["bars"].get(s, []))
        for x, y in wins:
            have = sum(1 for t in range(x, y + 1, M) if t in got)
            if have >= 0.9 * ((y - x) // M + 1):
                continue
            fetch_bars(A, s, x, y, got)
        out["bars"][s] = pack(got)
        out["done"][s] = key
        if i % 10 == 0 or i == len(syms):
            save()
            print(f"  {v} bars {i}/{len(syms)}", flush=True)
    save()
    print(f"{v} done: {len(syms)} coins", flush=True)


def fetch_btc(a):
    path = os.path.join(a.dir, "xh_btc.json")
    out = json.load(open(path)) if os.path.exists(path) else {"bars": []}
    got = unpack(out["bars"])
    t1 = int(time.time()) // M * M - M
    t0 = t1 - int(a.days * 86400)
    A = X.ADAPT[BTC[0]]()
    t = t0
    while t < t1:
        e = min(t + 24 * 3600, t1)
        if sum(1 for x in range(t, e, M) if x in got) < 0.9 * (e - t) // M:
            fetch_bars(A, BTC[1], t, e, got)
            json.dump({"bars": pack(got)}, open(path + ".tmp", "w"))
            os.replace(path + ".tmp", path)
        t = e
    print(f"btc done: {len(got)} bars", flush=True)


def cmd_fetch(a):
    th = []
    jobs = [(v, lambda v=v: fetch_venue(v, a)) for v in a.venues.split(",")] + [("btc", lambda: fetch_btc(a))]
    for name, fn in jobs:
        def run(name=name, fn=fn):
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                print(f"{name} FAILED {repr(e)[:200]}", flush=True)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        th.append(t)
    for t in th:
        t.join()
    print("fetch done", flush=True)
    return 0


def load(a):
    """Events from fundxv's files (with hour turnover), long bars and funding per venue+coin."""
    evs, data = [], {}
    xa = SimpleNamespace(dir=a.dir, venues=a.venues, thr=a.thr)
    base, _ = X.load(xa)
    for v in a.venues.split(","):
        p1, p2 = os.path.join(a.dir, f"xv_{v}.json"), os.path.join(a.dir, f"xh_{v}.json")
        if not (os.path.exists(p1) and os.path.exists(p2)):
            continue
        st, h = json.load(open(p1)), json.load(open(p2))
        for s in h["bars"]:
            pp = unpack(h["bars"][s])
            data[(v, s)] = {"p": pp, "last": max(pp) if pp else 0,
                            "fund": sorted((int(t), f) for t, f in st["funding"].get(s, []))}
    for e in base:
        if (e["v"], e["sym"]) in data:
            evs.append(e)
    pb = os.path.join(a.dir, "xh_btc.json")
    btc = unpack(json.load(open(pb))["bars"]) if os.path.exists(pb) else {}
    return evs, data, btc


def near(p, t, back=3):
    for k in range(back + 1):
        x = p.get(t - k * M)
        if x:
            return x
    return None


_PATH = {}


def path_of(e, d, D):
    """Per event: forward-filled 1m opens T+1m..T+24h as an array and the running worst return (prefix min)."""
    k = (e["v"], e["sym"], e["T"], d)
    if k not in _PATH:
        p, T = D["p"], e["T"]
        p0 = p[T]
        xs, pm, last, worst = array("d"), array("d"), p0, 0.0
        for i in range(1, MAXH // M + 1):
            x = p.get(T + i * M) or last
            last = x
            worst = min(worst, d * (x / p0 - 1))
            xs.append(x)
            pm.append(-worst)  # non-decreasing: bisect for the first stop crossing
        _PATH[k] = (xs, pm)
    return _PATH[k]


def run_trade(e, d, hold, stop, thr, D, btc, c):
    """d = -1 short / +1 long; entry T bar open; returns trade dict or None (no exit bar)."""
    p, T = D["p"], e["T"]
    p0 = p.get(T)
    if not p0:
        return None
    t_exit, why = T + hold[1], hold[0]
    if hold[0] == "until":
        for t, f in D["fund"]:
            if T < t <= t_exit and abs(f) * 100 < thr / 2:
                t_exit, why = t, "normal"
                break
    if t_exit > D["last"]:
        return None
    xs, pm = path_of(e, d, D)
    n = max(1, min(len(xs), (t_exit - T) // M))
    if stop is not None:
        j = bisect.bisect_left(pm, stop - 1e-12, 0, n)
        if j < n:
            t_exit, n, why = T + (j + 1) * M, j + 1, "stop"
    px_exit, mae = xs[n - 1], -pm[n - 1]
    price = d * (px_exit / p0 - 1)
    fund = sum(-d * f * (near(p, t, 5) or p0) / p0 for t, f in D["fund"] if T < t <= t_exit)
    net = price + fund - 2 * c
    b0, b1 = near(btc, T, 5), near(btc, t_exit, 5)
    hedged = net - d * (b1 / b0 - 1) if b0 and b1 else None
    return {"t": T, "T": T, "t_out": t_exit, "net": net, "usd": net * 1000, "price": price, "fund": fund,
            "hedged": hedged, "mae": mae, "why": why, "v": e["v"], "sym": e["sym"], "base": e["base"], "f": e["f"],
            "nset": sum(1 for t, _ in D["fund"] if T < t <= t_exit)}


def cell(evs, data, btc, side, thr, hold, stop, vs, a, ca, flush):
    busy, out = {}, []
    for e in evs:
        if e["v"] not in vs or abs(e["f"]) * 100 < thr or (e["f"] < 0) != (side < 0):
            continue
        k = (e["v"], e["sym"])
        if busy.get(k, 0) >= e["T"]:
            continue
        ca.fee = X.FEES[e["v"]]
        c = flush.cost_side(a.usd, e["turn60"], None, ca)
        r = run_trade(e, side, hold, stop, thr, data[k], btc, c)
        if r:
            r["usd"] = r["net"] * a.usd
            busy[k] = r["t_out"]
            out.append(r)
    return out


def cmd_study(a):
    sys.path.insert(0, a.dir)
    import flush
    ca = SimpleNamespace(fee=0.0, min_half_spread=a.min_half_spread, book_mult=1.0, turn_cap=0.02)
    evs, data, btc = load(a)
    if not evs:
        print("no events with long bars (run fundxv fetch, then fundhold fetch)")
        return 1
    t0, t1 = evs[0]["T"], evs[-1]["T"]
    days = max((t1 - t0) / 86400, 1)
    mid = t0 + (t1 - t0) / 2
    print(f"HOLD THE FUNDING PAYER'S SIDE: {len(evs)} settlements |f| >= {a.thr}% with bars, "
          f"{time.strftime('%Y-%m-%d', time.gmtime(t0))} .. {time.strftime('%Y-%m-%d', time.gmtime(t1))} ({days:.0f} d); "
          f"${a.usd:,.0f}/trade, entry = T bar open (first trade after the settlement), exits/stops on 1m opens "
          f"(wicks unseen), funding paid/received at each settlement while held; BTC bars {len(btc)}")
    print("columns: price = price part, fund = funding part (negative = paid), hedged = net minus BTC's move "
          "(alt beta check), MAE = worst 1m open against the position (liquidation risk: 3x isolated ~ -30%)")

    def hh(h):
        return f"{h['mean'] * 100:+6.2f}%" if h else "   n/a "

    sets = [("your accounts", X.ACCOUNTS), ("all venues", X.VENUES)]
    keep = {}
    for side, sname in ((-1, "SHORT after f <= -thr"), (1, "LONG after f >= +thr")):
        print(f"\n=== {sname} ===")
        for thr in a.groups:
            for hold in HOLDS:
                for stop in STOPS:
                    for name, vs in sets:
                        rs = cell(evs, data, btc, side, thr, hold, stop, vs, a, ca, flush)
                        keep[(side, thr, hold[0], stop, name)] = rs
                        if len(rs) < 5:
                            continue
                        s = flush.summary(rs, days)
                        h1 = flush.summary([r for r in rs if r["t"] < mid], days / 2)
                        h2 = flush.summary([r for r in rs if r["t"] >= mid], days / 2)
                        hd = [r["hedged"] for r in rs if r["hedged"] is not None]
                        st_n = sum(1 for r in rs if r["why"] == "stop")
                        print(f"  |f|>={thr:<3g} {hold[0]:<5} stop {('%d%%' % (stop * 100)) if stop else 'none':<4} "
                              f"{name:<13} {flush.fmt(s)} H1 {hh(h1)} H2 {hh(h2)} ${s['usd_d']:5.0f}/d | "
                              f"price {stt.mean(r['price'] for r in rs) * 100:+.2f} fund {stt.mean(r['fund'] for r in rs) * 100:+.2f} "
                              f"hedged {(stt.mean(hd) * 100 if hd else 0):+.2f} | stops {st_n} "
                              f"MAE med {sorted(r['mae'] for r in rs)[len(rs) // 2] * 100:+.1f} "
                              f"worst {min(r['mae'] for r in rs) * 100:+.1f}")
                print()

    print("=== ROBUSTNESS: without the top coins by $ (coin = base, all venues) and leave-one-coin-out ===")
    for side in (-1, 1):
        for thr in a.groups:
            for hn in ("4h", "24h", "until"):
                for stop in (0.15, None):
                    for name, _ in sets:
                        rs = keep.get((side, thr, hn, stop, name)) or []
                        if len(rs) < 10:
                            continue
                        head = (f"{'SHORT' if side < 0 else 'LONG '} |f|>={thr:<3g} {hn:<5} stop "
                                f"{('%d%%' % (stop * 100)) if stop else 'none':<4} {name:<13}")
                        print("  " + X.robust_line(head, rs, days, mid, flush))
        print()

    for side in (-1, 1):
        rs = keep.get((side, 1.0, "24h", None, "all venues")) or []
        if not rs:
            continue
        print(f"=== {'SHORT' if side < 0 else 'LONG'} |f| >= 1% 24h no stop, all venues: top coins and worst 10 ===")
        by = {}
        for r in rs:
            by.setdefault(r["base"], []).append(r)
        for b, v in sorted(by.items(), key=lambda kv: -abs(sum(r["usd"] for r in kv[1])))[:12]:
            print(f"  {b:<10} {len(v):3d}x ${sum(r['usd'] for r in v):+8,.0f} venues {sorted({r['v'] for r in v})}")
        for r in sorted(rs, key=lambda r: r["net"])[:10]:
            print(f"  worst {time.strftime('%m-%d %H:%M', time.gmtime(r['T']))} {r['v']:<6} {r['sym']:<14} "
                  f"f {r['f'] * 100:+.2f}% net {r['net'] * 100:+.1f}% (price {r['price'] * 100:+.1f} fund "
                  f"{r['fund'] * 100:+.1f}, {r['nset']} settl) MAE {r['mae'] * 100:+.1f}")
        print()
    return 0


def run_bracket(e, d, tp, sl, cap, D, c):
    """12-14 bracket: enter at the T bar open on side d, exit at the first 1m open at >= +tp or <= -sl from entry, else
    at T + cap. Funding received/paid at every settlement held. Opens only (a wick through both is unseen)."""
    p, T = D["p"], e["T"]
    p0 = p.get(T)
    if not p0 or T + cap > D["last"]:
        return None
    last, t_exit, why, mae, px_exit = p0, T + cap, "cap", 0.0, None
    for i in range(1, cap // M + 1):
        x = p.get(T + i * M) or last
        last = x
        r = d * (x / p0 - 1)
        mae = min(mae, r)
        if r >= tp or r <= -sl:
            t_exit, why, px_exit = T + i * M, "tp" if r >= tp else "sl", x
            break
    px_exit = px_exit or last
    price = d * (px_exit / p0 - 1)
    fund = sum(-d * f * (near(p, t, 5) or p0) / p0 for t, f in D["fund"] if T < t <= t_exit)
    return {"t": T, "T": T, "t_out": t_exit, "net": price + fund - 2 * c, "price": price, "fund": fund, "why": why,
            "mae": mae, "v": e["v"], "sym": e["sym"], "base": e["base"], "f": e["f"]}


def interval_of(D, T):
    """Funding interval in hours at T from the gap to the previous settlement in the history (None if unknown)."""
    ts = [t for t, _ in D["fund"] if t < T]
    return round((T - ts[-1]) / 3600) if ts else None


# ---------------------------------------------------------------- 12-14: live-measured settlements (recorder + books)
def rec_events(a):
    """Negative-funding settlements the LIVE side saw: fundlive recorder 'done' rows (paid f, else predicted) from
    --live (path or http URL; |f| >= 0.5% on every venue incl. hourly coins, hl >= 0.1%) plus every enter/skip row of
    the drift books' trades.jsonl in --books (comma list: the live book and its paper twin also logged hourly coins
    from 0.3% on 12-11..12-12, incl. ones they skipped). -> {(v, sym, T): (f, source)}"""
    import urllib.request
    out = {}

    def lines(src):
        if src.startswith("http"):
            with urllib.request.urlopen(src, timeout=120) as r:
                for ln in io.TextIOWrapper(r, encoding="utf-8"):
                    yield ln
        else:
            with open(src) as fh:
                yield from fh
    if a.live:
        for ln in lines(a.live):
            if '"done"' not in ln:
                continue
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            f = r.get("f_paid") if r.get("f_paid") is not None else r.get("f_pred")
            if r.get("k") == "done" and f is not None and r.get("v") in X.ADAPT:
                out[(r["v"], r["sym"], int(r["T"]))] = (float(f), "recorder")
    for src in [x for x in (a.books or "").split(",") if x]:
        for ln in lines(src):
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("k") not in ("enter", "skip") or r.get("f") is None or not r.get("T") or r.get("v") not in X.ADAPT:
                continue
            k = (r["v"], r["sym"], int(r["T"]))
            if k not in out:
                out[k] = (float(r["f"]), "book:" + os.path.basename(os.path.dirname(src)))
    return {k: x for k, x in out.items() if x[0] < 0}


def cmd_recfetch(a):
    """1m opens T-62m .. T+24h+2m and the coin's funding history for every live-measured negative settlement, from
    the venues' public APIs -> DIR/xr.json (checkpointed every 10 events; rerun resumes)."""
    os.makedirs(a.dir, exist_ok=True)
    path = os.path.join(a.dir, "xr.json")
    out = json.load(open(path)) if os.path.exists(path) else {"ev": {}, "fund": {}}
    evs = rec_events(a)
    src = {}
    for k, (f, s_) in evs.items():
        src[s_.split(":")[0]] = src.get(s_.split(":")[0], 0) + 1
    ts = [k[2] for k in evs]
    print(f"{len(evs)} live-measured negative settlements {src}"
          + (f", {time.strftime('%m-%d %H:%M', time.gmtime(min(ts)))} .. "
             f"{time.strftime('%m-%d %H:%M', time.gmtime(max(ts)))} UTC" if ts else ""), flush=True)
    now = int(time.time())
    ad = {}

    def save():
        json.dump(out, open(path + ".tmp", "w"))
        os.replace(path + ".tmp", path)
    for i, ((v, sym, T), (f, s_)) in enumerate(sorted(evs.items(), key=lambda kv: kv[0][2]), 1):
        key = f"{v}|{sym}|{T}"
        end = min(T + MAXH + 2 * M, now - M)
        old = out["ev"].get(key)
        if old and old.get("end", 0) >= end:
            continue
        try:
            A = ad.get(v) or ad.setdefault(v, X.ADAPT[v]())
            if v == "gate" and not getattr(A, "_u", False):
                A.universe()
                A._u = True
            got, turn = {}, {}
            t = T - 62 * M
            while t <= end:
                e = min(t + CHUNK - M, end)
                for r in A.bars(sym, t, e) or []:
                    if r[1]:
                        got[int(r[0]) // M * M] = r[1]
                        if len(r) > 2 and r[2]:
                            turn[int(r[0]) // M * M] = r[2]
                t = e + M
            fk = f"{v}|{sym}"
            if fk not in out["fund"] or out["fund"][fk]["to"] < end:
                fr = A.funding(sym, T - 2 * 86400)
                out["fund"][fk] = {"to": end, "rows": [[int(x), y] for x, y in fr]}
            out["ev"][key] = {"v": v, "sym": sym, "T": T, "f": f, "src": s_, "end": end, "p": pack(got),
                              "turn60": sum(turn.get(T - 60 * M + j * M, 0.0) for j in range(60))}
        except Exception as e:  # noqa: BLE001
            print(f"  {key}: FAILED {repr(e)[:120]}", flush=True)
        if i % 10 == 0:
            save()
            print(f"  {i}/{len(evs)}", flush=True)
    save()
    print(f"recfetch done: {len(out['ev'])} events with bars in {path}", flush=True)
    return 0


def load_rec(a):
    """(evs, data, btc) for cmd_bracket from DIR/xr.json: one data entry per event (its own window + coin funding)."""
    j = json.load(open(os.path.join(a.dir, "xr.json")))
    evs, data = [], {}
    for key, r in j["ev"].items():
        p = unpack(r["p"])
        if not p.get(r["T"]):
            continue
        fund = sorted((int(t), f) for t, f in j["fund"].get(f"{r['v']}|{r['sym']}", {}).get("rows", []))
        data[(r["v"], r["sym"])] = data.get((r["v"], r["sym"])) or {"p": {}, "last": 0, "fund": fund}
        D = data[(r["v"], r["sym"])]
        D["p"].update(p)
        D["last"] = max(D["last"], max(p))
        evs.append({"v": r["v"], "sym": r["sym"], "base": X.base_of(r["v"], r["sym"]), "T": r["T"], "f": r["f"],
                    "turn60": r.get("turn60") or 2e6 / 24, "src": r.get("src")})   # no turnover read: $2M/d floor
    evs.sort(key=lambda e: e["T"])
    return evs, data, {}


def bracket_trades(evs, data, d, tp, sl, cap_s, vs, grp, a, ca, flush):
    """Trades of one bracket cell: side d after settled f <= -bar (bar1h for coins whose history gap <= 1 h), group
    all / 1h / 4h+, one position per venue+coin at a time."""
    busy, rs = {}, []
    for e in evs:
        if e["v"] not in vs or e["f"] >= 0:
            continue
        k = (e["v"], e["sym"])
        D = data[k]
        iv = interval_of(D, e["T"])
        hourly = iv is not None and iv <= 1
        if grp == "1h" and not hourly or grp == "4h+" and (iv is None or iv < 4):
            continue
        if abs(e["f"]) * 100 < (a.bar1h if hourly else a.bar) or busy.get(k, 0) >= e["T"]:
            continue
        ca.fee = X.FEES[e["v"]]
        c = flush.cost_side(a.usd, e["turn60"], None, ca)
        r = run_bracket(e, d, tp / 100, sl / 100, cap_s, D, c)
        if r:
            r["usd"] = r["net"] * a.usd
            busy[k] = r["t_out"]
            rs.append(r)
    return rs


def ex_top(rs, k=3):
    """Trades without the k coins (base) that made the most $."""
    by = {}
    for r in rs:
        by[r["base"]] = by.get(r["base"], 0.0) + r["usd"]
    top = set(sorted(by, key=lambda b: -by[b])[:k])
    return [r for r in rs if r["base"] not in top]


def cmd_bracket(a):
    """12-14 (Jerome: 'reverse it', LONG after negative funding, TP +8% / SL -4%; 4 h+ coins at f <= -0.5%, 1 h coins
    at f <= -0.3%): the drift book's paper rule on 90 d of bars. One position per venue+coin at a time.
    --grid (12-14, Jerome: which TP / SL is best?): every TP x SL x cap cell for the long side, ranked; a cell counts
    only with n >= --min-n and BOTH time halves positive; ex-top-3-coin mean shown as a luck check."""
    sys.path.insert(0, a.dir)
    import flush
    ca = SimpleNamespace(fee=0.0, min_half_spread=a.min_half_spread, book_mult=1.0, turn_cap=0.02)
    evs, data, btc = load_rec(a) if getattr(a, "rec", False) else load(a)
    if not evs:
        print("no events with long bars (run fundxv fetch, then fundhold fetch)")
        return 1
    t0, t1 = evs[0]["T"], evs[-1]["T"]
    days = max((t1 - t0) / 86400, 1)
    mid = t0 + (t1 - t0) / 2
    if getattr(a, "rec", False):
        src = {}
        for e in evs:
            src[(e.get("src") or "?").split(":")[0]] = src.get((e.get("src") or "?").split(":")[0], 0) + 1
        hr = sum(1 for e in evs if (interval_of(data[(e["v"], e["sym"])], e["T"]) or 99) <= 1)
        print(f"LIVE-MEASURED SET (xr.json): {len(evs)} settlements {src}, {hr} on hourly coins, "
              f"{time.strftime('%m-%d %H:%M', time.gmtime(t0))} .. {time.strftime('%m-%d %H:%M', time.gmtime(t1))} UTC; "
              f"halves = first / second half of that span (short: read halves loosely)")
    print(f"BRACKET after negative funding: {len(evs)} settlements |f| >= {a.thr}% with bars ({days:.0f} d), "
          f"${a.usd:,.0f}/trade, entry T bar open, exits on 1m opens (wicks unseen: a real stop fills worse), funding "
          f"booked at each settlement held, cost/side = taker fee + spread + impact. Bar: 1 h coins {a.bar1h}%, "
          f"others {a.bar}% (hourly 0.3-0.5% only if the files were fetched with --thr 0.3)")
    print("break-even win rate before costs for TP x / SL y = y / (x + y): 8/4 -> 33%")

    def hh(h):
        return f"{h['mean'] * 100:+6.2f}%" if h else "   n/a "

    def row(rs):
        s_ = flush.summary(rs, days)
        h1 = flush.summary([r for r in rs if r["t"] < mid], days / 2)
        h2 = flush.summary([r for r in rs if r["t"] >= mid], days / 2)
        xt = ex_top(rs)
        nt = sum(1 for r in rs if r["why"] == "tp")
        ns = sum(1 for r in rs if r["why"] == "sl")
        return s_, h1, h2, (stt.mean(r["net"] for r in xt) if xt else None), nt, ns

    sets = (("bitget+bybit", ("bitget", "bybit")), ("your accounts", X.ACCOUNTS), ("all venues", X.VENUES))
    if a.grid:
        cells = []
        for name, vs in sets:
            for grp in ("all", "1h", "4h+"):
                for cap_h in a.caps:
                    for tp in a.tps:
                        for sl in a.sls:
                            rs = bracket_trades(evs, data, 1, tp, sl, int(cap_h * 3600), vs, grp, a, ca, flush)
                            if len(rs) < 5:
                                continue
                            s_, h1, h2, xt, nt, ns = row(rs)
                            ok = s_["n"] >= a.min_n and h1 and h2 and h1["mean"] > 0 and h2["mean"] > 0
                            cells.append((name, grp, cap_h, tp, sl, s_, h1, h2, xt, nt, ns, ok))
        for name, _ in sets:
            for grp in ("all", "1h", "4h+"):
                sub = [c for c in cells if c[0] == name and c[1] == grp]
                if not sub:
                    continue
                print(f"\n=== LONG after f <= -bar | {name} | {grp} coins: every cell by mean "
                      f"(* = n >= {a.min_n} and both halves > 0; ex3 = mean without the top 3 coins) ===")
                for c in sorted(sub, key=lambda c: -c[5]["mean"]):
                    _, _, cap_h, tp, sl, s_, h1, h2, xt, nt, ns, ok = c
                    mark = "*" if ok else " "
                    ref = "  <- 8/4" if (tp, sl) == (8.0, 4.0) else ""
                    print(f" {mark} TP {tp:>4g} SL {sl:>3g} cap {cap_h:>3g}h  {flush.fmt(s_)} H1 {hh(h1)} H2 {hh(h2)} "
                          f"ex3 {(xt * 100 if xt is not None else 0):+6.2f}% ${s_['usd_d']:6.0f}/d "
                          f"tp {nt / s_['n'] * 100:3.0f}% sl {ns / s_['n'] * 100:3.0f}%{ref}")
        print("\n=== TOP 10 passing cells per venue set (all coins), vs 8/4 ===")
        for name, _ in sets:
            ok = [c for c in cells if c[0] == name and c[1] == "all" and c[11]]
            print(f"  {name}: {len(ok)} of {sum(1 for c in cells if c[0] == name and c[1] == 'all')} cells pass")
            for c in sorted(ok, key=lambda c: -c[5]["mean"])[:10]:
                print(f"    TP {c[3]:>4g} SL {c[4]:>3g} cap {c[2]:>3g}h mean {c[5]['mean'] * 100:+.2f}% n {c[5]['n']} "
                      f"H1 {hh(c[6])} H2 {hh(c[7])} ex3 {(c[8] or 0) * 100:+.2f}% ${c[5]['usd_d']:.0f}/d")
            for c in cells:
                if c[0] == name and c[1] == "all" and (c[3], c[4]) == (8.0, 4.0):
                    print(f"    8/4 cap {c[2]:g}h: mean {c[5]['mean'] * 100:+.2f}% n {c[5]['n']} H1 {hh(c[6])} "
                          f"H2 {hh(c[7])} ex3 {(c[8] or 0) * 100:+.2f}% {'passes' if c[11] else 'FAILS'}")
        return 0

    for d, dn in ((1, "LONG after f <= -bar (Jerome's rule)"), (-1, "SHORT after f <= -bar (old side, same bracket)")):
        print(f"\n=== {dn} ===")
        for tp, sl in a.brackets:
            for cap_h in a.caps:
                for name, vs in sets:
                    for grp in ("all", "1h", "4h+"):
                        rs = bracket_trades(evs, data, d, tp, sl, int(cap_h * 3600), vs, grp, a, ca, flush)
                        if len(rs) < 5:
                            continue
                        s_, h1, h2, xt, nt, ns = row(rs)
                        print(f"  TP {tp:g}/SL {sl:g} cap {cap_h:g}h {name:<13} {grp:<4} {flush.fmt(s_)} H1 {hh(h1)} "
                              f"H2 {hh(h2)} ex3 {(xt or 0) * 100:+.2f}% ${s_['usd_d']:5.0f}/d | tp {nt} sl {ns} "
                              f"cap {len(rs) - nt - ns}")
                print()
    return 0

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    for name in ("fetch", "study", "bracket", "recfetch"):
        p = sp.add_parser(name)
        p.add_argument("--dir", default="/tmp/fx")
        p.add_argument("--venues", default=",".join(X.VENUES))
        p.add_argument("--thr", type=float, default=0.5)
        if name in ("recfetch", "bracket"):
            p.add_argument("--live", default="", help="fundlive live.jsonl path or http URL")
            p.add_argument("--books", default="", help="comma list of drift book trades.jsonl paths")
        if name == "bracket":
            p.add_argument("--rec", action="store_true", help="use DIR/xr.json (recfetch) instead of the 90 d files")
        if name == "fetch":
            p.add_argument("--days", type=float, default=92)
        elif name == "bracket":
            p.add_argument("--bar", type=float, default=0.5)
            p.add_argument("--bar1h", type=float, default=0.3)
            p.add_argument("--brackets", type=lambda s: [tuple(float(y) for y in x.split("/")) for x in s.split(",")],
                           default=[(8.0, 4.0), (4.0, 2.0), (8.0, 8.0)])
            p.add_argument("--caps", type=lambda s: [float(x) for x in s.split(",")], default=[4.0, 24.0])
            p.add_argument("--grid", action="store_true", help="every TP x SL x cap cell for the long side, ranked")
            p.add_argument("--tps", type=lambda s: [float(x) for x in s.split(",")], default=[4.0, 6.0, 8.0, 10.0, 15.0])
            p.add_argument("--sls", type=lambda s: [float(x) for x in s.split(",")], default=[2.0, 3.0, 4.0, 6.0, 8.0])
            p.add_argument("--min-n", type=int, default=30)
            p.add_argument("--usd", type=float, default=1000)
            p.add_argument("--min-half-spread", type=float, default=0.0003)
        else:
            p.add_argument("--groups", type=lambda s: [float(x) for x in s.split(",")], default=[0.5, 1.0, 2.0])
            p.add_argument("--usd", type=float, default=1000)
            p.add_argument("--min-half-spread", type=float, default=0.0003)
    a = ap.parse_args(argv)
    return {"fetch": cmd_fetch, "study": cmd_study, "bracket": cmd_bracket, "recfetch": cmd_recfetch}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
