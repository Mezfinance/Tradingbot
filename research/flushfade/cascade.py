"""Market-wide cascade fades (12-10, Jerome picked it after study2: single-coin flush fades failed, but buying after
MARKET-WIDE dumps held: n 28 in 90 d, +3.88% mean, 82% win). This extends it to ~1 year and asks how big it can trade.

One rule, kept simple: a market-wide dump = the minute when at least B% of Bybit USDT perps (24h turnover >= $2M,
>= 40 coins with data) are down >= D% over the last 15 minutes (first crossing; one event per dump window). Buy at
the next minute's open (lag rows 3 and 5 min too), sell at the open H minutes later (fixed holds 15 / 60 / 240).
Baskets: BTC, ETH, DUMPED (every coin down >= D% at the trigger, split by book depth so each coin's impact is the
same) and ALL (every coin, split by depth). Read only, stdlib, public Bybit endpoints; flush.py (beside it) for the
HTTP pacing, 1m klines, costs and bootstrap.

  python cascade.py probe  --dir /tmp/cs --ff /tmp/ff     # universe, one 5m page, which /tmp/ff inputs exist
  python cascade.py bars5  --dir /tmp/cs --days 365       # 5m closes + turnover per coin (resumable: b5/SYM.csv.gz)
  python cascade.py events --dir /tmp/cs                  # 5m breadth -> dump windows (windows.json) + counts
  python cascade.py win    --dir /tmp/cs                  # 1m bars of every coin around each window (resumable)
  python cascade.py study  --dir /tmp/cs --ff /tmp/ff > cascade.txt
  python cascade.py all    --dir /tmp/cs --ff /tmp/ff     # bars5 -> events (events.txt) -> win -> study (cascade.txt)

Costs per coin and side: taker 0.055% + half spread (books.json, x --spread-mult on the entry side: spreads widen
in a dump) + linear book walk 0.25% x size / depth within 0.5% (beyond the depth: 0.10 sqrt(extra / 24 x hour
turnover)). Depth during a dump = normal depth (flush books.json) x the dump-depth ratio measured by the live
recorder (live.jsonl: book depth at real dumps / normal depth for the same coin; capped at 1) x the venue multiple
of the set (xbooks.json: summed perp depth / Bybit depth per coin). Caveats: perps delisted during the year are
missing (survivorship); 1m opens; books are snapshots, not history.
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
from array import array
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import flush  # noqa: E402

M = 60
B5 = 300
MIN_COINS = 40
DS = [3.0, 5.0]
BS = [25.0, 40.0, 60.0]
HOLDS = [15, 60, 240]
LAGS = [1, 3, 5]
BASKETS = ["BTC", "ETH", "DUMPED", "ALL", "MEMES", "MEMEDUMP"]
# 12-11 Jerome: established meme perps as their own baskets (MEMES = every meme perp at the trigger, MEMEDUMP = the
# memes that were down >= D% themselves). Bases after stripping Bybit's 1000/1000000 prefixes and 1000 suffix.
MEME_BASES = {"DOGE", "SHIB", "PEPE", "WIF", "BONK", "FLOKI", "POPCAT", "BRETT", "MEW", "FARTCOIN", "PENGU", "TRUMP",
              "MOODENG", "GOAT", "PNUT", "SPX", "NEIROCTO", "NEIROETH", "NEIRO", "MOG", "TURBO", "BOME", "MEME",
              "PEOPLE", "BABYDOGE", "CAT", "DOGS", "ACT", "CHILLGUY", "MELANIA", "PIPPIN", "AI16Z", "PUMP", "MYRO",
              "SLERF", "WEN", "BAN", "HIPPO", "DEGEN", "TOSHI", "SUNDOG", "PEIPEI", "LADYS", "COQ", "MOCA", "BOOK",
              "PONKE", "GIGA", "MICHI", "RATS", "ORDI", "SATS", "WOJAK", "ANDY", "APU", "MAGA", "FWOG", "ZEREBRO",
              "BANANAS31", "GRIFFAIN", "VINE", "USELESS", "TROLL", "HOSICO", "PUMPFUN"}


def meme_base(sym):
    """Bybit symbol -> base for the meme list: 1000PEPEUSDT -> PEPE, SHIB1000USDT -> SHIB, 1000000MOGUSDT -> MOG."""
    b = sym[:-4] if sym.endswith("USDT") else sym
    b = b.lstrip("0123456789")
    if b.endswith("1000"):
        b = b[:-4]
    return b


def is_meme(sym):
    return meme_base(sym) in MEME_BASES


def get_universe(a):
    """Core = Bybit USDT perps >= --min-turn 24h turnover (breadth is measured on these only); plus meme perps
    >= --meme-min-turn as extras (core False): traded in the MEMES / MEMEDUMP baskets, never counted in breadth."""
    u = flush.universe(min(a.min_turn, a.meme_min_turn))
    out = []
    for r in u:
        core = r["turn24h"] >= a.min_turn or r["symbol"] == "BTCUSDT"
        if core or is_meme(r["symbol"]):
            r["core"] = core
            out.append(r)
    return out


def core_set(d):
    u = json.load(open(os.path.join(d, "universe.json")))
    return {r["symbol"] for r in u if r.get("core", True)}
ACCOUNT_PERPS = ["bybit_perp", "okx_perp", "bitget_perp", "gate_perp", "hl_perp"]
ALL_PERPS = ACCOUNT_PERPS + ["binance_perp"]
SETS = [("bybit only", ["bybit_perp"]), ("your accounts", ACCOUNT_PERPS), ("all perps", ALL_PERPS)]
SIZES = [10000, 30000, 100000, 300000, 1000000]


def klines_iv(sym, start, end, iv):
    """Bars of interval iv minutes [start, end) -> list of (t, close, turnover) ascending."""
    rows, e = {}, end
    while e > start:
        res = None
        for i in range(6):
            res = flush.get("kline", {"category": "linear", "symbol": sym, "interval": str(iv), "start": start * 1000,
                                      "end": (e - 1) * 1000, "limit": 1000})
            if res is not None:
                break
            time.sleep(5 + 5 * i)
        if res is None:
            print(f"  WARN {sym}: {iv}m page failed 6x, history cut", flush=True)
            break
        lst = res.get("list") or []
        if not lst:
            break
        for r in lst:
            t = int(r[0]) // 1000
            if start <= t < end:
                rows[t] = (t, float(r[4]), float(r[6]))
        first = min(int(r[0]) // 1000 for r in lst)
        if first >= e or len(lst) < 2:
            break
        e = first
    return [rows[t] for t in sorted(rows)]


def cmd_probe(a):
    os.makedirs(a.dir, exist_ok=True)
    u = get_universe(a)
    print(f"universe: {sum(1 for r in u if r['core'])} core + {sum(1 for r in u if not r['core'])} extra meme Bybit USDT perps with 24h turnover >= ${a.min_turn:,.0f}; BTC {'in' if any(r['symbol'] == 'BTCUSDT' for r in u) else 'MISSING'}, "
          f"ETH {'in' if any(r['symbol'] == 'ETHUSDT' for r in u) else 'MISSING'}")
    mm = sorted(r["symbol"] for r in u if is_meme(r["symbol"]))
    print(f"meme perps in universe: {len(mm)} (>= ${a.meme_min_turn:,.0f}/24h; * = in core): "
          + " ".join(r["symbol"] + ("*" if r["core"] else "") for r in sorted(u, key=lambda r: r["symbol"]) if is_meme(r["symbol"])))
    up = os.path.join(a.dir, "universe.json")
    json.dump(u, open(up, "w"))  # probe starts a run: always the current universe (bars5/win/study read it)
    fu = os.path.join(a.ff, "universe.json")
    if os.path.isdir(a.ff) and not os.path.exists(fu):  # flush.py books / multi.py xbooks need it (after a wiped /tmp)
        json.dump(u, open(fu, "w"))
        print(f"wrote {fu} (was missing)")
    now = int(time.time()) // B5 * B5
    rows = klines_iv("BTCUSDT", now - 2 * 86400, now, 5)
    print(f"BTCUSDT 5m: {len(rows)} bars in 2 d (expect ~576), last {time.strftime('%m-%d %H:%M', time.gmtime(rows[-1][0])) if rows else '-'} UTC")
    for f in ("books.json", "xbooks.json", "live.jsonl"):
        p = os.path.join(a.ff, f)
        print(f"{p}: {'%d bytes' % os.path.getsize(p) if os.path.exists(p) else 'MISSING'}")
    print("probe done")
    return 0


def cmd_bars5(a):
    flush.RATE.gap = 1.0 / a.rps
    os.makedirs(os.path.join(a.dir, "b5"), exist_ok=True)
    up = os.path.join(a.dir, "universe.json")
    u = json.load(open(up)) if os.path.exists(up) else get_universe(a)
    if not os.path.exists(up):
        json.dump(u, open(up, "w"))
    end = int(time.time()) // B5 * B5
    start = end - int(a.days * 86400)
    todo = [r["symbol"] for r in u if not os.path.exists(os.path.join(a.dir, "b5", r["symbol"] + ".csv.gz"))]
    print(f"bars5: {len(u)} coins, {len(todo)} to fetch, {a.days:g} d", flush=True)
    done = [0]
    lock = threading.Lock()

    def one(s):
        rows = klines_iv(s, start, end, 5)
        p = os.path.join(a.dir, "b5", s + ".csv.gz")
        with gzip.open(p + ".tmp", "wt") as f:
            for t, c, v in rows:
                f.write("%d,%.10g,%.6g\n" % (t, c, v))
        os.replace(p + ".tmp", p)
        with lock:
            done[0] += 1
            if done[0] % 10 == 0 or done[0] == len(todo):
                print(f"  {done[0]}/{len(todo)} ({s}: {len(rows)} bars)", flush=True)

    with ThreadPoolExecutor(a.threads) as ex:
        list(ex.map(one, todo))
    print("bars5 done", flush=True)
    return 0


def _b5_files(d, keep=None):
    out = []
    for fn in sorted(os.listdir(os.path.join(d, "b5"))):
        if fn.endswith(".csv.gz") and (keep is None or fn[:-7] in keep):
            out.append((fn[:-7], os.path.join(d, "b5", fn)))
    return out


def load_b5_grid(d, keep=None):
    """Memory-lean 5m load (12-12: the old list-of-tuples load needed ~3 GB for 200 coins x 1 y and died on
    the 1 GB helper). Pass 1 streams each file for its first/last time, pass 2 fills one float32 array per coin
    on the shared 5m grid (NaN = missing). -> (t0, n, {sym: array('f')})."""
    files = _b5_files(d, keep)
    t0 = t1 = None
    for s, path in files:
        first = last = None
        with gzip.open(path, "rt") as f:
            for line in f:
                t = int(line.split(",", 1)[0])
                if first is None:
                    first = t
                last = t
        if first is None:
            continue
        t0 = first if t0 is None else min(t0, first)
        t1 = last if t1 is None else max(t1, last)
    if t0 is None:
        return None, 0, {}
    n = (t1 - t0) // B5 + 1
    arrs = {}
    for s, path in files:
        ar = None
        with gzip.open(path, "rt") as f:
            for line in f:
                t, c, _ = line.split(",")
                if ar is None:
                    ar = array("f", [math.nan]) * n
                ar[(int(t) - t0) // B5] = float(c)
        if ar is not None:
            arrs[s] = ar
    return t0, n, arrs


def cmd_events(a):
    core = core_set(a.dir)
    t0, n, arrs = load_b5_grid(a.dir, core)
    if not arrs:
        print("no 5m bars (run bars5 first)")
        return 1
    series = arrs
    print(f"events: {len(arrs)} core coins loaded on {n} 5m slots, scanning", file=sys.stderr, flush=True)
    btc = arrs.get("BTCUSDT")
    cand, counts = [], {(d, b): 0 for d in DS for b in BS}
    last_hit = {(d, b): -10 ** 9 for d in DS for b in BS}
    for i in range(3, n):
        rs = []
        for ar in arrs.values():
            c1, c0 = ar[i], ar[i - 3]
            if c1 == c1 and c0 == c0 and c0 > 0:
                rs.append(c1 / c0 - 1)
        if len(rs) < MIN_COINS:
            continue
        for d in DS:
            share = 100.0 * sum(1 for r in rs if r <= -d / 100) / len(rs)
            for b in BS:
                if share >= b:
                    if i - last_hit[(d, b)] > a.merge_h * 3600 // B5:
                        counts[(d, b)] += 1
                    last_hit[(d, b)] = i
        share = 100.0 * sum(1 for r in rs if r <= -a.d / 100) / len(rs)
        if share >= a.b:
            br = btc[i] / btc[i - 3] - 1 if btc and btc[i] == btc[i] and btc[i - 3] == btc[i - 3] else float("nan")
            cand.append((t0 + i * B5, share, len(rs), br))
    wins = []
    for t, share, nv, br in cand:
        if wins and t - wins[-1]["t_last"] <= a.merge_h * 3600 and t - wins[-1]["t_first"] <= 20 * 3600:
            w = wins[-1]
            w["t_last"] = t
            if share > w["peak"]:
                w["peak"], w["n_coins"] = share, nv
            if br == br:
                w["btc_min"] = min(w["btc_min"], br)
        else:
            wins.append({"id": len(wins), "t_first": t, "t_last": t, "peak": share, "n_coins": nv,
                         "btc_min": br if br == br else 0.0})
    json.dump(wins, open(os.path.join(a.dir, "windows.json"), "w"))
    days = (n * B5) / 86400
    print(f"EVENTS on 5m bars: {len(series)} coins, {days:.0f} d ({time.strftime('%Y-%m-%d', time.gmtime(t0))} .. "
          f"{time.strftime('%Y-%m-%d', time.gmtime(t0 + n * B5))}); 15-min return <= -D% on >= B% of coins "
          f"(>= {MIN_COINS} with data), hits within {a.merge_h:g} h merged")
    print("  events per year by cell (5m bars; the 1m study re-detects inside each window):")
    for d in DS:
        print("   " + "  ".join(f"D {d:g}% B {b:g}%: {counts[(d, b)]:4d} ({counts[(d, b)] / days * 365:5.0f}/yr)" for b in BS))
    print(f"  windows for the 1m fetch (D {a.d:g}% B {a.b:g}%): {len(wins)}")
    by_m = {}
    for w in wins:
        k = time.strftime("%Y-%m", time.gmtime(w["t_first"]))
        by_m[k] = by_m.get(k, 0) + 1
    print("  per month: " + ", ".join(f"{k} {v}" for k, v in sorted(by_m.items())))
    print("  biggest 25 by peak breadth:")
    for w in sorted(wins, key=lambda w: -w["peak"])[:25]:
        print(f"    {time.strftime('%Y-%m-%d %H:%M', time.gmtime(w['t_first']))} peak {w['peak']:5.1f}% of "
              f"{w['n_coins']} coins, BTC 15m low {w['btc_min'] * 100:+.1f}%, length "
              f"{(w['t_last'] - w['t_first']) / 60:.0f} min")
    print("events done")
    return 0


def cmd_win(a):
    flush.RATE.gap = 1.0 / a.rps
    wins = json.load(open(os.path.join(a.dir, "windows.json")))
    u = [r["symbol"] for r in json.load(open(os.path.join(a.dir, "universe.json")))]
    have = {fn[:-7] for fn in os.listdir(os.path.join(a.dir, "b5")) if fn.endswith(".csv.gz")}
    u = [s for s in u if s in have]
    os.makedirs(os.path.join(a.dir, "win"), exist_ok=True)
    todo = [w for w in wins if not os.path.exists(os.path.join(a.dir, "win", f"W{w['id']}.json.gz"))]
    print(f"win: {len(wins)} windows, {len(todo)} to fetch, {len(u)} coins each", flush=True)
    for k, w in enumerate(todo, 1):
        s0, s1 = w["t_first"] - 60 * M, w["t_last"] + 300 * M

        def one(s):
            return s, [(t, o, c, v) for t, o, h, l, c, v in flush.klines(s, s0, s1)]

        with ThreadPoolExecutor(a.threads) as ex:
            got = dict(ex.map(one, u))
        got = {s: r for s, r in got.items() if r}
        p = os.path.join(a.dir, "win", f"W{w['id']}.json.gz")
        with gzip.open(p + ".tmp", "wt") as f:
            json.dump({"w": w, "bars": got}, f)
        os.replace(p + ".tmp", p)
        print(f"  window {k}/{len(todo)} W{w['id']} {time.strftime('%Y-%m-%d %H:%M', time.gmtime(w['t_first']))}: "
              f"{len(got)} coins", flush=True)
    print("win done", flush=True)
    return 0


# ---------------- study ----------------
def depth_inputs(ff, cap_mult):
    """-> books {sym: {half_spread, depth_ask, depth_bid}}, venue multiples {set: {sym: x}}, set default, dump ratio."""
    bp = os.path.join(ff, "books.json")
    books = json.load(open(bp)) if os.path.exists(bp) else {}
    vm, vdef = {name: {} for name, _ in SETS}, {name: 1.0 for name, _ in SETS}
    xp = os.path.join(ff, "xbooks.json")
    if os.path.exists(xp):
        import multi
        xb = multi.median_books(json.load(open(xp)))
        for name, vs in SETS:
            for s, b in xb.items():
                by = (b.get("bybit_perp") or {}).get("ask", 0)
                if by > 0:
                    vm[name][s] = sum((b.get(v) or {}).get("ask", 0) for v in vs) / by
            # majors (BTC/ETH are not in xbooks): median multiple of the 20 deepest coins on Bybit
            deep = sorted(xb, key=lambda s: -(xb[s].get("bybit_perp") or {}).get("ask", 0))[:20]
            xs = [vm[name][s] for s in deep if s in vm[name]]
            vdef[name] = stt.median(xs) if xs else 1.0
    ratios = []
    lp = os.path.join(ff, "live.jsonl")
    if os.path.exists(lp):
        for line in open(lp):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("type") != "entry" or not r.get("entry"):
                continue
            b = books.get(r.get("sym"))
            if b and b.get("depth_ask", 0) > 0 and r["entry"].get("d_ask", 0) > 0:
                ratios.append(r["entry"]["d_ask"] / b["depth_ask"])
    dump = stt.median(ratios) if ratios else None
    return books, vm, vdef, dump, len(ratios)


def triggers(bars, d, b, core=None):
    """First minute where >= b% of core coins are down >= d% over 15 min. -> (t, share, n valid core, dumped list
    (all coins), returns of all coins) or None. core None = every coin counts."""
    closes = {s: {t: c for t, o, c, v in rows} for s, rows in bars.items()}
    ts = sorted({t for rows in bars.values() for t, *_ in rows})
    for t in ts:
        rs = {}
        for s, cs in closes.items():
            c1, c0 = cs.get(t), cs.get(t - 15 * M)
            if c1 and c0:
                rs[s] = c1 / c0 - 1
        rc = rs if core is None else {k: v for k, v in rs.items() if k in core}
        if len(rc) < MIN_COINS:
            continue
        share = 100.0 * sum(1 for r in rc.values() if r <= -d / 100) / len(rc)
        dumped = [s for s, r in rs.items() if r <= -d / 100]
        if share >= b:
            return t, share, len(rc), dumped, rs
    return None


def basket_trade(bars, members, te, hold, S, books, vmult, vdef, dump, ca, spread_mult):
    """Buy $S split by depth across members at the open of minute te, sell at the open of te + hold."""
    legs = []
    for s in members:
        rows = {t: (o, v) for t, o, c, v in bars.get(s, [])}
        p0, p1 = (rows.get(te) or (None,))[0], (rows.get(te + hold * M) or (None,))[0]
        if not p0 or not p1:
            continue
        turn60 = sum(rows.get(te - k * M, (0, 0))[1] for k in range(1, 61))
        bk = books.get(s) or {}
        x = vmult.get(s, vdef) * dump
        depth = max(1.0, min(bk.get("depth_ask", 0), bk.get("depth_bid", 0)) * x) if bk else 0.0
        legs.append((s, p0, p1, turn60, bk, depth, x))
    if not legs:
        return None
    tot_depth = sum(l[5] for l in legs)
    out_g = out_n = 0.0
    for s, p0, p1, turn60, bk, depth, x in legs:
        w = depth / tot_depth if tot_depth > 0 else 1.0 / len(legs)
        size = S * w
        b_in = {"half_spread": bk.get("half_spread", ca.min_half_spread) * spread_mult,
                "depth_ask": bk.get("depth_ask", 0) * x, "depth_bid": bk.get("depth_bid", 0) * x} if bk else None
        b_out = {"half_spread": bk.get("half_spread", ca.min_half_spread),
                 "depth_ask": bk.get("depth_ask", 0) * x, "depth_bid": bk.get("depth_bid", 0) * x} if bk else None
        g = p1 / p0 - 1
        c = flush.cost_side(size, turn60, b_in, ca, 1) + flush.cost_side(size, turn60, b_out, ca, -1)
        out_g += w * g
        out_n += w * (g - c)
    return out_g, out_n, len(legs), tot_depth


def stats(rs, years, t_mid):
    if not rs:
        return None
    v = [r["net"] for r in rs]
    lo, hi = flush.boot(rs)
    h1 = [r["net"] for r in rs if r["t"] < t_mid]
    h2 = [r["net"] for r in rs if r["t"] >= t_mid]
    return {"n": len(v), "py": len(v) / years, "mean": stt.mean(v), "med": sorted(v)[len(v) // 2],
            "win": sum(1 for x in v if x > 0) / len(v), "lo": lo, "hi": hi,
            "h1": stt.mean(h1) if h1 else None, "h2": stt.mean(h2) if h2 else None}


def fs(s):
    if not s:
        return "n    0"
    ci = f"[{s['lo'] * 100:+5.2f},{s['hi'] * 100:+5.2f}]" if s["lo"] is not None else "[  n/a  ]"
    h = "/".join(f"{x * 100:+.2f}" if x is not None else "n/a" for x in (s["h1"], s["h2"]))
    return (f"n {s['n']:3d} {s['py']:5.1f}/yr mean {s['mean'] * 100:+6.2f}% med {s['med'] * 100:+6.2f}% "
            f"win {s['win'] * 100:3.0f}% 90% {ci} H {h}")


def cmd_study(a):
    ca = SimpleNamespace(fee=0.00055, min_half_spread=a.min_half_spread, book_mult=1.0)
    books, vm, vdef, dump_meas, n_dump = depth_inputs(a.ff, 1.0)
    dump = a.dump_mult if a.dump_mult > 0 else min(1.0, dump_meas) if dump_meas else 1.0
    wdir = os.path.join(a.dir, "win")
    files = sorted(os.listdir(wdir), key=lambda f: int(f[1:].split(".")[0])) if os.path.isdir(wdir) else []
    core = core_set(a.dir) if os.path.exists(os.path.join(a.dir, "universe.json")) else None
    if not files:
        print("no windows (run events + win first)")
        return 1
    series_days = a.days
    print(f"MARKET-WIDE CASCADE FADES: {len(files)} dump windows over ~{series_days:g} d of Bybit USDT perps "
          f"(24h turnover >= $2M today; delisted perps missing). Trigger = first minute >= B% of coins down >= D% over "
          f"15 min (>= {MIN_COINS} coins); buy the open of trigger + lag, sell the open H min later.")
    print(f"costs: taker {ca.fee * 100:.3f}%/side + half spread (entry x{a.spread_mult:g}) + book walk; dump depth = "
          f"normal x {dump:.2f} ({'measured' if dump_meas else 'default'}: live recorder median ratio "
          f"{dump_meas if dump_meas else float('nan'):.2f} over {n_dump} dumps, capped at 1) x venue multiple "
          f"(majors: " + ", ".join(f"{n} x{vdef[n]:.1f}" for n, _ in SETS) + "); base rows at $10k, Bybit only.")
    years = series_days / 365.0
    ev = {}  # (d, b) -> list of event dicts
    for fn in files:
        with gzip.open(os.path.join(wdir, fn), "rt") as f:
            W = json.load(f)
        bars = {s: [tuple(x) for x in rows] for s, rows in W["bars"].items()}
        for d in DS:
            for b in BS:
                tr = triggers(bars, d, b, core)
                if not tr:
                    continue
                t, share, nv, dumped, rs = tr
                e = {"t": t, "share": share, "nv": nv, "btc": rs.get("BTCUSDT"), "n_dump": sum(1 for x in dumped if core is None or x in core), "trades": {},
                     "n_meme": sum(1 for x in rs if is_meme(x)), "n_memedump": sum(1 for x in dumped if is_meme(x))}
                incore = (lambda x: core is None or x in core)
                groups = {"BTC": ["BTCUSDT"], "ETH": ["ETHUSDT"], "DUMPED": [x for x in dumped if incore(x)],
                          "ALL": [x for x in rs if incore(x)],
                          "MEMES": [x for x in rs if is_meme(x)], "MEMEDUMP": [x for x in dumped if is_meme(x)]}
                for bk_name, mem in groups.items():
                    for lag in LAGS:
                        for h in HOLDS:
                            for name, _ in SETS:
                                for S in ([10000] if (lag != 1) else SIZES):
                                    if name != "bybit only" and (lag != 1):
                                        continue
                                    r = basket_trade(bars, mem, t + lag * M, h, S, books, vm[name], vdef[name], dump,
                                                     ca, a.spread_mult)
                                    if r:
                                        e["trades"][(bk_name, lag, h, name, S)] = r
                ev.setdefault((d, b), []).append(e)
        del bars, W
    all_t = [e["t"] for es in ev.values() for e in es]
    t_mid = (min(all_t) + max(all_t)) / 2 if all_t else 0

    def rows_of(es, key):
        return [{"t": e["t"], "net": e["trades"][key][1], "gross": e["trades"][key][0]} for e in es if key in e["trades"]]

    print("\n=== GRID: basket x hold, lag 1 min, $10k, Bybit only ===")
    for d in DS:
        for b in BS:
            es = ev.get((d, b), [])
            print(f"  D {d:g}% B {b:g}%: {len(es)} events ({len(es) / years:.1f}/yr), median coins dumped "
                  f"{stt.median([e['n_dump'] for e in es]) if es else 0:.0f}, memes in data / dumped "
                  f"{stt.median([e['n_meme'] for e in es]) if es else 0:.0f} / {stt.median([e['n_memedump'] for e in es]) if es else 0:.0f}")
            for bk_name in BASKETS:
                for h in HOLDS:
                    print(f"    {bk_name:<7} hold {h:3d}m  " + fs(stats(rows_of(es, (bk_name, 1, h, 'bybit only', 10000)), years, t_mid)))
    print("\n=== ENTRY LAG (min after the trigger), $10k, Bybit only ===")
    for d in DS:
        for b in (40.0,):
            es = ev.get((d, b), [])
            for bk_name in ("DUMPED", "BTC", "MEMEDUMP"):
                for h in HOLDS:
                    cells = []
                    for lag in LAGS:
                        s = stats(rows_of(es, (bk_name, lag, h, "bybit only", 10000)), years, t_mid)
                        cells.append(f"lag {lag} {s['mean'] * 100:+.2f}% win {s['win'] * 100:.0f}%" if s else f"lag {lag} n/a")
                    print(f"  D {d:g} B {b:g} {bk_name:<7} hold {h:3d}m  " + " | ".join(cells))
    print("\n=== BTC ITSELF DOWN >= 2% AT THE TRIGGER vs NOT (lag 1, $10k, Bybit) ===")
    for d in DS:
        es = ev.get((d, 40.0), [])
        for h in HOLDS:
            for bk_name in ("DUMPED", "BTC"):
                big = [e for e in es if e["btc"] is not None and e["btc"] <= -0.02]
                small = [e for e in es if e not in big]
                print(f"  D {d:g} B 40 {bk_name:<7} hold {h:3d}m  BTC<=-2%: " + fs(stats(rows_of(big, (bk_name, 1, h, 'bybit only', 10000)), years, t_mid))
                      + "\n" + " " * 34 + "other:    " + fs(stats(rows_of(small, (bk_name, 1, h, 'bybit only', 10000)), years, t_mid)))
    print("\n=== CAPACITY: net mean and $ per year by basket size (lag 1) ===")
    print("  depth per event = sum over the basket's coins of depth within 0.5% x dump ratio x venue multiple; "
          "$/yr = mean x size x events/yr (one trade per event)")
    for d in DS:
        for b in (25.0, 40.0):
            es = ev.get((d, b), [])
            if not es:
                continue
            for bk_name in ("DUMPED", "BTC", "ETH", "ALL", "MEMES", "MEMEDUMP"):
                for h in (60, 240):
                    print(f"  D {d:g}% B {b:g}% {bk_name} hold {h}m ({len(es) / years:.1f} events/yr)")
                    for name, _ in SETS:
                        cells = []
                        dep = [e["trades"][(bk_name, 1, h, name, 10000)][3] for e in es
                               if (bk_name, 1, h, name, 10000) in e["trades"]]
                        for S in SIZES:
                            s = stats(rows_of(es, (bk_name, 1, h, name, S)), years, t_mid)
                            cells.append(f"${S / 1000:,.0f}k {s['mean'] * 100:+.2f}% ${s['mean'] * S * s['py']:,.0f}/yr"
                                         if s else f"${S / 1000:,.0f}k n/a")
                        print(f"    {name:<14} depth med ${stt.median(dep) if dep else 0:>11,.0f} | " + " | ".join(cells))
    print("\n=== EVENTS (D 3% B 40%): trigger, breadth, BTC 15m, coins dumped, DUMPED / BTC net at hold 60 and 240 ($10k, Bybit) ===")
    for e in sorted(ev.get((3.0, 40.0), []), key=lambda e: e["t"]):
        def g(k):
            r = e["trades"].get(k)
            return f"{r[1] * 100:+6.2f}%" if r else "   n/a"
        print(f"  {time.strftime('%Y-%m-%d %H:%M', time.gmtime(e['t']))} {e['share']:5.1f}% of {e['nv']:3d} BTC "
              f"{(e['btc'] or 0) * 100:+5.1f}% dumped {e['n_dump']:3d} | DUMPED {g(('DUMPED', 1, 60, 'bybit only', 10000))} "
              f"{g(('DUMPED', 1, 240, 'bybit only', 10000))} | BTC {g(('BTC', 1, 60, 'bybit only', 10000))} "
              f"{g(('BTC', 1, 240, 'bybit only', 10000))}")
    print("study done")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    for name in ("probe", "bars5", "events", "win", "study", "all"):
        p = sp.add_parser(name)
        p.add_argument("--dir", default="/tmp/cs")
        p.add_argument("--ff", default="/tmp/ff")
        p.add_argument("--min-turn", type=float, default=2e6)
        p.add_argument("--meme-min-turn", type=float, default=2e5, help="meme perps kept down to this 24h turnover (baskets only)")
        p.add_argument("--days", type=float, default=365)
        p.add_argument("--rps", type=float, default=6)
        p.add_argument("--threads", type=int, default=3)
        p.add_argument("--d", type=float, default=3.0, help="window detection: 15-min drop (%%), loosest cell")
        p.add_argument("--b", type=float, default=25.0, help="window detection: share of coins (%%), loosest cell")
        p.add_argument("--merge-h", type=float, default=4.0)
        p.add_argument("--min-half-spread", type=float, default=0.0003)
        p.add_argument("--spread-mult", type=float, default=2.0)
        p.add_argument("--dump-mult", type=float, default=0.0, help="0 = measured from live.jsonl (capped at 1)")
    a = ap.parse_args(argv)
    if a.cmd == "all":
        return cmd_all(a)
    return {"probe": cmd_probe, "bars5": cmd_bars5, "events": cmd_events, "win": cmd_win, "study": cmd_study}[a.cmd](a)


def cmd_all(a):
    """bars5 -> events (DIR/events.txt) -> win -> study (DIR/cascade.txt); progress stays on stdout. Resumable."""
    import contextlib
    os.makedirs(a.dir, exist_ok=True)
    for name, fn, out in (("bars5", cmd_bars5, None), ("events", cmd_events, "events.txt"),
                          ("win", cmd_win, None), ("study", cmd_study, "cascade.txt")):
        print(f"== {name} {time.strftime('%H:%M:%S', time.gmtime())} UTC", flush=True)
        if out:
            with open(os.path.join(a.dir, out), "w") as f, contextlib.redirect_stdout(f):
                rc = fn(a)
        else:
            rc = fn(a)
        if rc:
            print(f"{name} failed ({rc})", flush=True)
            return rc
    print(f"all done {time.strftime('%H:%M:%S', time.gmtime())} UTC", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
