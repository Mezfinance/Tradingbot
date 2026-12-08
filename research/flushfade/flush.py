"""Alt flush fades: after a sharp 1-5 minute move on a volume spike in a Bybit USDT perp, trade AGAINST it
(long after a flush down, short after a spike up) and exit after a fixed number of minutes. Research only,
public endpoints, stdlib only, read-only. Three stages (run where Bybit answers: a Fly syd helper):

  python flush.py probe --dir /tmp/ff                       # universe + 1 day of bars on 3 coins + 3 books
  python flush.py bars  --dir /tmp/ff --days 90 [--resume]  # 1m bars of every Bybit USDT perp >= --min-turn/day
  python flush.py books --dir /tmp/ff                       # one order-book snapshot per coin (depth, spread)
  python flush.py study --dir /tmp/ff > study.txt           # offline

Signal (minute i, close-to-close): r = c[i] / c[i-k] - 1 for k in --ks (1,3,5 min). A flush DOWN is r <= -D,
a spike UP is r >= +D, counted at the minute it first crosses D (a continuing flush counts once per threshold) (D in --moves, % ), and the window's turnover must be >= M x the median minute turnover of
the 60 minutes before the window (M in --vols; 0 = no volume filter). Trade: enter at the OPEN of minute i+1 (one
minute of latency, no look-ahead), against the move (long after down, short after up); exit at the open of
minute i+1+H (H in --holds). One open position per coin per cell; a new signal while in a trade is skipped.
Cost per side = taker fee (--fee, 0.055%) + half the book spread from the snapshot (floor --min-half-spread)
+ impact: 0.25% x size / depth within 0.5% of mid (a linear book walk), with the snapshot depth divided by
--book-mult (2: books thin out in a flush); no book: 0.10 x sqrt(size / (24 x last hour's turnover)); cap 5%. Size = min(cap, --turn-cap x
that hour's turnover, the book's depth within 0.5% of mid from the snapshot); caps printed at $2k / $10k / $30k.

Report: every cell (k, D, M, side, H): n, signals/day, mean, median, win, 90% range of the mean (day-block
bootstrap), time halves, $/day at each cap, peak and p95 open positions (capital = positions x size).
Walk-forward pick: cells ranked on the first half only, shown with their second-half numbers (192 cells, so the
in-sample best is biased upward). Then the walk-forward winner in depth: market-wide (>= 5 coins moving the same
way within 2 minutes, or BTC moving >= 1% over the window) vs idiosyncratic, coin size bucket, top coins' share,
UTC hour block, worst 10.

Caveats: 1m bars, not ticks: a flush that reverts inside its own minute is invisible, and the i+1 open can be
better or worse than a real fill seconds after the signal. Depth/spread come from ONE snapshot taken now, not at
the time of each trade (flushes happen when books are thin, so the real cost at entry is likely higher).
Delisted perps are missing (survivorship). Funding is ignored (holds of minutes).
"""
import argparse
import gzip
import json
import math
import os
import random
import statistics as stt
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BYBIT = "https://api.bybit.com/v5/market"
UA = {"User-Agent": "Mozilla/5.0 (research)"}
M = 60


def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


class Rate:
    def __init__(self, rps):
        self.gap, self.lock, self.next = 1.0 / max(rps, 0.1), threading.Lock(), 0.0

    def wait(self):
        with self.lock:
            now = time.time()
            t = max(now, self.next)
            self.next = t + self.gap
        if t > now:
            time.sleep(t - now)


RATE = Rate(8)


def get(path, params, tries=4):
    url = f"{BYBIT}/{path}?{urllib.parse.urlencode(params)}"
    for i in range(tries):
        RATE.wait()
        try:
            j = fetch(url)
            if j.get("retCode") == 0:
                return j.get("result") or {}
            if j.get("retCode") in (10006, 10018):  # rate limit
                time.sleep(2 + 2 * i)
                continue
            return None
        except urllib.error.HTTPError as e:
            if e.code == 403 or e.code == 429:
                time.sleep(5 + 5 * i)
                continue
            if 400 <= e.code < 500:
                return None
            time.sleep(1 + i)
        except Exception:
            time.sleep(1 + i)
    return None


def universe(min_turn):
    info = get("instruments-info", {"category": "linear", "limit": 1000}) or {}
    syms = {}
    for r in info.get("list") or []:
        if r.get("status") == "Trading" and r.get("quoteCoin") == "USDT" and r.get("contractType") == "LinearPerpetual":
            syms[r["symbol"]] = int(r.get("launchTime") or 0) // 1000
    tick = get("tickers", {"category": "linear"}) or {}
    out = []
    for r in tick.get("list") or []:
        s = r.get("symbol")
        if s in syms:
            turn = float(r.get("turnover24h") or 0)
            if turn >= min_turn or s == "BTCUSDT":
                out.append({"symbol": s, "turn24h": turn, "launch": syms[s]})
    out.sort(key=lambda x: -x["turn24h"])
    return out


def klines(sym, start, end):
    """1m bars [start, end) in seconds -> list of (t, o, h, l, c, turnover) ascending."""
    rows, e = {}, end
    while e > start:
        res = None
        for i in range(6):  # a failed page used to end the coin's history early (silent truncation)
            res = get("kline", {"category": "linear", "symbol": sym, "interval": "1", "start": start * 1000,
                                "end": (e - 1) * 1000, "limit": 1000})
            if res is not None:
                break
            time.sleep(5 + 5 * i)
        if res is None:
            print(f"  WARN {sym}: kline page failed 6x at {time.strftime('%Y-%m-%d %H:%M', time.gmtime(e))}, history cut",
                  flush=True)
            break
        lst = res.get("list") or []
        if not lst:
            break
        for r in lst:
            t = int(r[0]) // 1000
            if start <= t < end:
                rows[t] = (t, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[6]))
        first = min(int(r[0]) // 1000 for r in lst)
        if first >= e or len(lst) < 2:
            break
        e = first
    return [rows[t] for t in sorted(rows)]


def write_bars(path, rows):
    with gzip.open(path + ".tmp", "wt") as f:
        for r in rows:
            f.write("%d,%.10g,%.10g,%.10g,%.10g,%.6g\n" % r)
    os.replace(path + ".tmp", path)


def read_bars(path):
    out = []
    with gzip.open(path, "rt") as f:
        for line in f:
            p = line.split(",")
            out.append((int(p[0]), float(p[1]), float(p[2]), float(p[3]), float(p[4]), float(p[5])))
    return out


def book_stats(sym):
    res = get("orderbook", {"category": "linear", "symbol": sym, "limit": 200})
    if not res or not res.get("b") or not res.get("a"):
        return None
    bids = [(float(p), float(q)) for p, q in res["b"]]
    asks = [(float(p), float(q)) for p, q in res["a"]]
    mid = (bids[0][0] + asks[0][0]) / 2
    d_b = sum(p * q for p, q in bids if p >= mid * 0.995)
    d_a = sum(p * q for p, q in asks if p <= mid * 1.005)
    return {"mid": mid, "half_spread": (asks[0][0] - bids[0][0]) / 2 / mid, "depth_bid": d_b, "depth_ask": d_a}


# ---------------- stages ----------------
def cmd_probe(a):
    os.makedirs(a.dir, exist_ok=True)
    u = universe(a.min_turn)
    print(f"universe: {len(u)} Bybit USDT perps with 24h turnover >= ${a.min_turn:,.0f} (BTCUSDT always kept)")
    for r in u[:5] + u[-3:]:
        print(f"  {r['symbol']:<16} turnover24h ${r['turn24h']:,.0f}")
    now = int(time.time()) // M * M
    for r in [u[0], u[len(u) // 2], u[-1]]:
        t0 = time.time()
        bars = klines(r["symbol"], now - 86400, now)
        print(f"  bars {r['symbol']:<16} {len(bars)} minutes in 1 day ({time.time()-t0:.1f}s); "
              f"first {bars[0] if bars else '-'}")
        print(f"  book {r['symbol']:<16} {book_stats(r['symbol'])}")
    print("probe done")
    return 0


def cmd_bars(a):
    RATE.gap = 1.0 / a.rps
    os.makedirs(os.path.join(a.dir, "bars"), exist_ok=True)
    u = universe(a.min_turn)
    json.dump(u, open(os.path.join(a.dir, "universe.json"), "w"))
    end = int(time.time()) // M * M
    start = end - int(a.days * 86400)
    def complete(r):  # resume keeps a file only if it covers >= 95% of the minutes since max(start, launch)
        p = os.path.join(a.dir, "bars", r["symbol"] + ".csv.gz")
        if not os.path.exists(p):
            return False
        with gzip.open(p, "rt") as f:
            n = sum(1 for _ in f)
        return n >= 0.95 * (end - max(start, r["launch"])) / M
    todo = [r for r in u if not (a.resume and complete(r))]
    print(f"universe {len(u)}, to fetch {len(todo)}, window {time.strftime('%Y-%m-%d %H:%M', time.gmtime(start))} .. "
          f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(end))} UTC, {a.threads} threads at {a.rps} rps", flush=True)
    lock, done = threading.Lock(), [0]

    def work():
        while True:
            with lock:
                if not todo:
                    return
                r = todo.pop(0)
            s = max(start, r["launch"])
            rows = klines(r["symbol"], s, end)
            write_bars(os.path.join(a.dir, "bars", r["symbol"] + ".csv.gz"), rows)
            with lock:
                done[0] += 1
                print(f"  {done[0]}/{len(u)} {r['symbol']:<16} {len(rows)} bars", flush=True)

    th = [threading.Thread(target=work) for _ in range(a.threads)]
    for t in th:
        t.start()
    for t in th:
        t.join()
    print("bars done", flush=True)
    return 0


def cmd_books(a):
    RATE.gap = 1.0 / a.rps
    u = json.load(open(os.path.join(a.dir, "universe.json")))
    out = {}
    for i, r in enumerate(u, 1):
        b = book_stats(r["symbol"])
        if b:
            out[r["symbol"]] = b
        if i % 50 == 0:
            print(f"  books {i}/{len(u)}", flush=True)
    json.dump(out, open(os.path.join(a.dir, "books.json"), "w"))
    print(f"books done: {len(out)}", flush=True)
    return 0


# ---------------- study ----------------
def find_signals(bars, ks, Ds, sym):
    """Minutes where |c[i]/c[i-k]-1| first CROSSES a threshold D (it was below D the minute before), per k and
    direction, so a flush that keeps going counts once per threshold. Returns signal dicts (no costs)."""
    n = len(bars)
    t = [b[0] for b in bars]
    c = [b[4] for b in bars]
    o = [b[1] for b in bars]
    tv = [b[5] for b in bars]
    dmin = min(Ds)
    sig = []
    lo = max(ks) + M + 1
    for k in ks:
        r = [0.0] * n
        for i in range(k, n):
            if c[i - k] > 0 and t[i] - t[i - k] == k * M:
                r[i] = c[i] / c[i - k] - 1
        cand = [i for i in range(lo, n - 1) if abs(r[i]) >= dmin]
        for i in cand:
            sgn = 1 if r[i] > 0 else -1
            prev = r[i - 1] * sgn
            xs = [D for D in Ds if abs(r[i]) >= D and prev < D]
            if not xs:
                continue
            base = sorted(tv[i - k - M + 1:i - k + 1])[M // 2]
            win = sum(tv[i - k + 1:i + 1])
            vr = win / (k * base) if base > 0 else 99.0
            sig.append({"sym": sym, "t": t[i], "k": k, "r": r[i], "vr": vr, "xs": xs,
                        "turn60": sum(tv[i - M + 1:i + 1])})
    return sig, t, o


def attach_exits(sig, t, o, holds):
    idx = {tt: j for j, tt in enumerate(t)}
    for s in sig:
        e_t = s["t"] + M
        j = idx.get(e_t)
        s["entry"] = o[j] if j is not None else None
        s["exits"] = {}
        for h in holds:
            jj = idx.get(e_t + h * M)
            s["exits"][h] = o[jj] if jj is not None else None
        s["t_in"] = e_t


def cost_side(size, turn60, book, a, side=1):
    """fee + half spread + impact. With a book: walking a roughly linear book to 0.5% costs on average
    0.25% x size / depth(0.5%), with depth divided by --book-mult (books are thinner during a flush). Without a
    book: shortbook rule 0.10 x sqrt(size / daily turnover), daily = 24 x the last hour."""
    hs = max(a.min_half_spread, (book or {}).get("half_spread", a.min_half_spread))
    depth = ((book["depth_ask"] if side > 0 else book["depth_bid"]) / a.book_mult) if book else 0
    if depth > 0:
        imp = 0.0025 * size / depth if size <= depth else 0.0025 + 0.10 * math.sqrt((size - depth) / max(turn60 * 24, 1))
    else:
        imp = 0.10 * math.sqrt(size / (turn60 * 24)) if turn60 > 0 else 0.05
    return a.fee + hs + min(imp, 0.05)


def run_cell(sigs, books, k, D, Mv, side, H, cap, a):
    """side +1 = long after a flush down, -1 = short after a spike up."""
    busy, out = {}, []
    for s in sigs:
        if s["k"] != k or s["vr"] < Mv:
            continue
        if D not in s["xs"] or (side > 0) != (s["r"] < 0):
            continue
        if busy.get(s["sym"], 0) > s["t_in"] - 1:
            continue
        p_in, p_out = s["entry"], s["exits"].get(H)
        if not p_in or not p_out:
            continue
        b = books.get(s["sym"])
        depth = (b["depth_ask"] if side > 0 else b["depth_bid"]) if b else 0
        size = min(cap, a.turn_cap * s["turn60"], depth if b else cap)
        if size <= 0:
            continue
        gross = side * (p_out / p_in - 1)
        net = gross - cost_side(size, s["turn60"], b, a, side) - cost_side(size, s["turn60"], b, a, -side)
        busy[s["sym"]] = s["t_in"] + H * M
        out.append({"sym": s["sym"], "t": s["t_in"], "t_out": s["t_in"] + H * M, "net": net, "gross": gross,
                    "size": size, "usd": net * size, "r": s["r"], "mkt": s.get("mkt", False), "vr": s["vr"]})
    return out


def boot(rs, reps=1000, seed=0):
    by = {}
    for r in rs:
        by.setdefault(r["t"] // 86400, []).append(r["net"])
    g = list(by.values())
    if len(g) < 3:
        return None, None
    rnd, m = random.Random(seed), []
    for _ in range(reps):
        tot = n = 0
        for _ in g:
            x = g[rnd.randrange(len(g))]
            tot += sum(x)
            n += len(x)
        m.append(tot / n)
    m.sort()
    return m[int(0.05 * reps)], m[int(0.95 * reps) - 1]


def conc(rs):
    ev = sorted([(r["t"], 1) for r in rs] + [(r["t_out"], -1) for r in rs])
    cur = peak = 0
    lv = []
    for _, d in ev:
        cur += d
        peak = max(peak, cur)
        lv.append(cur)
    lv.sort()
    return peak, (lv[int(0.95 * len(lv))] if lv else 0)


def summary(rs, days):
    if not rs:
        return None
    v = [r["net"] for r in rs]
    lo, hi = boot(rs)
    return {"n": len(v), "pd": len(v) / days, "mean": stt.mean(v), "med": sorted(v)[len(v) // 2],
            "win": sum(1 for x in v if x > 0) / len(v), "lo": lo, "hi": hi, "usd_d": sum(r["usd"] for r in rs) / days}


def fmt(s):
    if not s:
        return "n    0"
    ci = f"[{s['lo']*100:+5.2f},{s['hi']*100:+5.2f}]" if s["lo"] is not None else "[  n/a  ]"
    return (f"n {s['n']:5d} {s['pd']:5.1f}/d mean {s['mean']*100:+6.2f}% med {s['med']*100:+6.2f}% "
            f"win {s['win']*100:3.0f}% 90% {ci}")


def cmd_study(a):
    u = json.load(open(os.path.join(a.dir, "universe.json")))
    books = json.load(open(os.path.join(a.dir, "books.json"))) if os.path.exists(os.path.join(a.dir, "books.json")) else {}
    ks = [int(x) for x in a.ks.split(",")]
    Ds = [float(x) / 100 for x in a.moves.split(",")]
    Ms = [float(x) for x in a.vols.split(",")]
    Hs = [int(x) for x in a.holds.split(",")]
    caps = [float(x) for x in a.caps.split(",")]
    sigs, t_lo, t_hi, btc, cov = [], None, None, {}, []
    for r in u:
        p = os.path.join(a.dir, "bars", r["symbol"] + ".csv.gz")
        if not os.path.exists(p):
            continue
        bars = read_bars(p)
        if len(bars) < 200:
            continue
        if r["symbol"] == "BTCUSDT":
            btc = {b[0]: b[4] for b in bars}
            continue
        cov.append((len(bars), bars[0][0], r["symbol"]))
        s, t, o = find_signals(bars, ks, Ds, r["symbol"])
        attach_exits(s, t, o, Hs)
        sigs.extend(s)
        t_lo = min(t_lo or t[0], t[0])
        t_hi = max(t_hi or t[-1], t[-1])
    if not sigs:
        print("no signals (no bars?)")
        return 1
    days = max(1.0, (t_hi - t_lo) / 86400)
    sigs.sort(key=lambda s: s["t"])
    # market-wide tag: >= 5 coins moving the same way (same k) within +-2 min, or BTC >= 1% over the window
    from collections import defaultdict
    bucket = defaultdict(set)
    for s in sigs:
        bucket[(s["k"], s["r"] > 0, s["t"] // 120)].add(s["sym"])
    for s in sigs:
        key = (s["k"], s["r"] > 0)
        b0 = s["t"] // 120
        coins = bucket[key + (b0,)] | bucket[key + (b0 - 1,)] | bucket[key + (b0 + 1,)]
        bt0, bt1 = btc.get(s["t"] - s["k"] * M), btc.get(s["t"])
        bmove = abs(bt1 / bt0 - 1) if bt0 and bt1 else 0
        s["mkt"] = len(coins) >= 5 or bmove >= 0.01
    mid = t_lo + (t_hi - t_lo) / 2
    late = [c for c in cov if c[1] > mid]
    names = ", ".join(c[2] + " " + time.strftime("%m-%d", time.gmtime(c[1])) for c in sorted(late)[:12])
    print(f"COVERAGE: {len(cov)} coins with bars; {len(late)} start after the half-way point ({names}); "
          f"median bars/coin {sorted(c[0] for c in cov)[len(cov) // 2]:,}" if cov else "COVERAGE: none")
    print(f"FLUSH FADES on {len({s['sym'] for s in sigs})} Bybit perps, {days:.1f} days "
          f"({time.strftime('%Y-%m-%d', time.gmtime(t_lo))} .. {time.strftime('%Y-%m-%d', time.gmtime(t_hi))}), "
          f"{len(sigs)} raw signals >= {min(Ds)*100:g}%; books for {len(books)} coins; entry = next minute open, "
          f"cost/side = fee {a.fee*100:.3f}% + half spread (floor {a.min_half_spread*100:.2f}%) + book walk (depth / {a.book_mult:g})")
    print(f"size = min(cap, {a.turn_cap*100:g}% of the last hour's turnover, book depth within 0.5%); 90% = day-block bootstrap\n")
    ref_cap = caps[1] if len(caps) > 1 else caps[0]
    cells = []
    for k in ks:
        for D in Ds:
            for Mv in Ms:
                for side in (1, -1):
                    for H in Hs:
                        rs = run_cell(sigs, books, k, D, Mv, side, H, ref_cap, a)
                        if len(rs) < a.min_n:
                            continue
                        h1 = [r for r in rs if r["t"] < mid]
                        h2 = [r for r in rs if r["t"] >= mid]
                        cells.append(((k, D, Mv, side, H), rs, summary(rs, days), summary(h1, days / 2),
                                      summary(h2, days / 2)))
    lab = lambda c: f"k{c[0]} {'down' if c[3] > 0 else 'up  '} {c[1]*100:3.0f}% vol>={c[2]:g}x hold {c[4]:2d}m"
    print(f"ALL CELLS (cap ${ref_cap:,.0f}), sorted by 90% low end; '*' = low end > 0 and both halves > 0")
    cells.sort(key=lambda c: -(c[2]["lo"] if c[2]["lo"] is not None else -9))
    for c in cells[:a.top]:
        ok = c[2]["lo"] is not None and c[2]["lo"] > 0 and c[3] and c[4] and c[3]["mean"] > 0 and c[4]["mean"] > 0
        print(f" {'*' if ok else ' '} {lab(c[0])}  {fmt(c[2])}  H1 {c[3]['mean']*100 if c[3] else 0:+5.2f}% "
              f"H2 {c[4]['mean']*100 if c[4] else 0:+5.2f}%  ${c[2]['usd_d']:,.0f}/d")
    print(f"  ({len(cells)} cells with n >= {a.min_n}; {sum(1 for c in cells if c[2]['mean'] > 0)} have mean > 0)")
    print("\nWALK-FORWARD: cells ranked on the FIRST half only (90% low end), shown on the second half")
    wf = sorted([c for c in cells if c[3] and c[3]["lo"] is not None], key=lambda c: -c[3]["lo"])[:10]
    for c in wf:
        print(f"  {lab(c[0])}  H1 {fmt(c[3])}\n  {'':<31}  H2 {fmt(c[4])}")
    if not wf:
        return 0
    best = wf[0]
    k, D, Mv, side, H = best[0]
    print(f"\nWALK-FORWARD WINNER {lab(best[0])} in depth")
    for cap in caps:
        rs = run_cell(sigs, books, k, D, Mv, side, H, cap, a)
        s = summary(rs, days)
        pk, p95 = conc(rs)
        print(f"  cap ${cap:>7,.0f}: {fmt(s)}  ${s['usd_d']:,.0f}/d, median size ${sorted(r['size'] for r in rs)[len(rs)//2]:,.0f}, "
              f"open positions peak {pk} / p95 {p95} -> capital ~${p95*cap:,.0f}-{pk*cap:,.0f}")
    rs = best[1]
    for name, f in (("idiosyncratic", lambda r: not r["mkt"]), ("market-wide", lambda r: r["mkt"])):
        print(f"  {name:<16} {fmt(summary([r for r in rs if f(r)], days))}")
    tv = {x["symbol"]: x["turn24h"] for x in u}
    for lo_, hi_ in ((0, 5e6), (5e6, 20e6), (20e6, 100e6), (100e6, 1e15)):
        sub = [r for r in rs if lo_ <= tv.get(r["sym"], 0) < hi_]
        print(f"  24h turnover ${lo_/1e6:g}-{hi_/1e6 if hi_ < 1e15 else 'inf'}M  {fmt(summary(sub, days))}")
    for h0 in range(0, 24, 6):
        sub = [r for r in rs if h0 <= (r["t"] % 86400) // 3600 < h0 + 6]
        print(f"  UTC {h0:02d}-{h0+6:02d}h        {fmt(summary(sub, days))}")
    by = {}
    for r in rs:
        by[r["sym"]] = by.get(r["sym"], 0) + r["usd"]
    tot = sum(by.values())
    top = sorted(by.items(), key=lambda x: -x[1])[:5]
    print(f"  top 5 coins by $: {', '.join(f'{s} ${v:,.0f}' for s, v in top)} of ${tot:,.0f} total")
    print("  worst 10:")
    for r in sorted(rs, key=lambda r: r["net"])[:10]:
        print(f"    {time.strftime('%Y-%m-%d %H:%M', time.gmtime(r['t']))} {r['sym']:<16} move {r['r']*100:+6.1f}% "
              f"vol {r['vr']:5.1f}x net {r['net']*100:+7.2f}% size ${r['size']:,.0f}{' MKT' if r['mkt'] else ''}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    for name in ("probe", "bars", "books", "study"):
        p = sp.add_parser(name)
        p.add_argument("--dir", default="/tmp/ff")
        p.add_argument("--min-turn", type=float, default=2e6)
        p.add_argument("--rps", type=float, default=8)
        if name == "bars":
            p.add_argument("--days", type=float, default=90)
            p.add_argument("--resume", action="store_true")
            p.add_argument("--threads", type=int, default=4)
        if name == "study":
            p.add_argument("--ks", default="1,3,5")
            p.add_argument("--moves", default="2,3,5,8")
            p.add_argument("--vols", default="0,3")
            p.add_argument("--holds", default="5,15,30,60")
            p.add_argument("--caps", default="2000,10000,30000")
            p.add_argument("--fee", type=float, default=0.00055)
            p.add_argument("--min-half-spread", type=float, default=0.0002)
            p.add_argument("--turn-cap", type=float, default=0.02)
            p.add_argument("--book-mult", type=float, default=2.0)
            p.add_argument("--min-n", type=int, default=30)
            p.add_argument("--top", type=int, default=40)
    a = ap.parse_args(argv)
    return {"probe": cmd_probe, "bars": cmd_bars, "books": cmd_books, "study": cmd_study}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
