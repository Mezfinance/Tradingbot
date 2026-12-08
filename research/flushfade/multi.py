"""Dump-buy (alt flush fade, long after a k-minute flush DOWN) across many venues, spot and perp, with leverage.
Research only, public endpoints, stdlib only, read-only. Needs flush.py beside it and its bars (flush.py bars).

  python multi.py xbooks --dir /tmp/ff --probe                 # 3 coins, every venue, prints what matched
  python multi.py xbooks --dir /tmp/ff --repeat 3 --every 600  # depth snapshots on every venue -> xbooks.json
  python multi.py lev    --dir /tmp/ff > lev.txt               # offline: venue sets x capital x leverage x stop

Venues (depth = $ within 0.5% of that venue's own mid, per side; each venue's price is checked against the Bybit
perp mid per token (3%, Korean venues 6%) so a same-ticker different coin is left out):
  perps: bybit, binance, okx, bitget, gate, hyperliquid      spot: bybit, binance, okx, upbit (KRW), bithumb (KRW)
  dex:   deepest DexScreener pair with the same base symbol, depth = 0.25% of the quote side (constant product)
Taker fee per venue in FEES (public base tier). Binance needs MZF Inc.; Upbit/Bithumb need a Korean account.

Trade (same as flush.py, fixed family): flush DOWN of >= --move % over --k minutes (first crossing), window volume
>= --vol x the prior hour's median minute, buy at the next minute's open, exit at the open --hold minutes later;
one position per coin. The buy is split over the set's venues in proportion to their ask depth; each venue's cost
= fee + half spread + linear walk 0.25% x part / (its depth / --book-mult) (beyond depth a sqrt tail); the exit
sells the same parts into the bid side. Size per trade = min(sum of ask depth, --turn-cap x the last hour's Bybit
turnover x (set depth / Bybit depth), margin room). Margin = perp part / leverage + spot/DEX part (spot is 1x).
Margin room = min(NAV / --slots, NAV - margin in open trades); fixed NAV (no compounding).
Leverage risk: the perp part is liquidated when a minute's low reaches entry x (1 - 1/L + 0.5%) (it loses its margin);
stop (5% / 10% below entry, on minute lows) exits at min(stop, that minute's open) minus --stop-slip.

Report: venue coverage and depth; then per hold: every venue set x NAV ($10k, $300k) x leverage (1/2/3x) x stop
(none/5%/10%): trades, $/day, mean net, win, max drawdown ($ and % of NAV), worst day, liquidations, stops, $/day in
each time half, median size, share of trades held back by margin. Worst 10 trades for the biggest row.

Caveats: depth from snapshots taken NOW, not at each dump (books thin in a flush: --book-mult 2 halves them);
signals and prices are Bybit's 1m bars and fills on other venues are assumed at the same price (arbitrage keeps
them within a few bps; KRW premium ignored); hyperliquid books are 20 levels (depth under-read); DEX depth assumes
a v2 pool (concentrated pools are deeper near the price). Delisted perps missing.
"""
import argparse
import json
import math
import os
import re
import statistics as stt
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flush  # noqa: E402

M = 60
PERPS = ["bybit_perp", "binance_perp", "okx_perp", "bitget_perp", "gate_perp", "hl_perp"]
SPOTS = ["bybit_spot", "binance_spot", "okx_spot", "upbit", "bithumb"]
FEES = {"bybit_perp": 0.00055, "binance_perp": 0.0005, "okx_perp": 0.0005, "bitget_perp": 0.0006,
        "gate_perp": 0.0005, "hl_perp": 0.00045, "bybit_spot": 0.001, "binance_spot": 0.001, "okx_spot": 0.001,
        "upbit": 0.0005, "bithumb": 0.0004, "dex": 0.003}
SETS = [("bybit perp", ["bybit_perp"]),
        ("perps no binance", ["bybit_perp", "okx_perp", "bitget_perp", "gate_perp", "hl_perp"]),
        ("all perps", PERPS),
        ("perps + spot", PERPS + SPOTS),
        ("perps + spot + dex", PERPS + SPOTS + ["dex"])]
UA = {"User-Agent": "Mozilla/5.0 (research)", "Content-Type": "application/json"}
_last = {}


def http(url, body=None, tries=3, gap=0.12):
    host = urllib.parse.urlparse(url).netloc
    for i in range(tries):
        w = _last.get(host, 0) + gap - time.time()
        if w > 0:
            time.sleep(w)
        _last[host] = time.time()
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=UA)
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (418, 429, 403):
                time.sleep(3 + 3 * i)
                continue
            return None
        except Exception:
            time.sleep(1 + i)
    return None


def split_mult(sym):
    """Bybit symbol -> (base, multiplier): 1000PEPEUSDT -> ('PEPE', 1000)."""
    b = sym[:-4] if sym.endswith("USDT") else sym
    m = re.match(r"^(1000000|100000|10000|1000)([A-Z0-9]+)$", b)
    return (m.group(2), int(m.group(1))) if m else (b, 1)


def depth_of(bids, asks):
    """bids/asks: lists of (price per token in USD, USD amount). -> mid, half spread, depth within 0.5%."""
    if not bids or not asks:
        return None
    bb, ba = max(p for p, _ in bids), min(p for p, _ in asks)
    if bb <= 0 or ba <= 0 or ba < bb:
        return None
    mid = (bb + ba) / 2
    return {"mid": mid, "hs": (ba - bb) / 2 / mid,
            "bid": sum(u for p, u in bids if p >= mid * 0.995), "ask": sum(u for p, u in asks if p <= mid * 1.005)}


class Venues:
    def __init__(self):
        self.okx_ct, self.gate_qm, self.krw = {}, {}, {}

    def setup(self):
        j = http("https://www.okx.com/api/v5/public/instruments?instType=SWAP") or {}
        for r in j.get("data") or []:
            if r.get("settleCcy") == "USDT":
                self.okx_ct[r["instId"]] = float(r.get("ctVal") or 0)
        j = http("https://api.gateio.ws/api/v4/futures/usdt/contracts") or []
        for r in j if isinstance(j, list) else []:
            self.gate_qm[r["name"]] = float(r.get("quanto_multiplier") or 0)
        j = http("https://api.upbit.com/v1/ticker?markets=KRW-USDT") or []
        if j:
            self.krw["upbit"] = float(j[0]["trade_price"])
        j = http("https://api.bithumb.com/public/ticker/USDT_KRW") or {}
        if (j.get("data") or {}).get("closing_price"):
            self.krw["bithumb"] = float(j["data"]["closing_price"])
        return {"okx_swaps": len(self.okx_ct), "gate_contracts": len(self.gate_qm), "krw": self.krw}

    # each returns list of candidates [(label, bids, asks)] with prices per TOKEN in USD and USD amounts
    def bybit(self, cat, sym, base):
        names = [sym] if cat == "linear" else [base + "USDT", "1000" + base + "USDT"]
        out = []
        for n in names:
            j = http(f"https://api.bybit.com/v5/market/orderbook?category={cat}&symbol={n}&limit=200") or {}
            r = j.get("result") or {}
            if r.get("b") and r.get("a"):
                _, mu = split_mult(n)
                out.append((n, [(float(p) / mu, float(p) * float(q)) for p, q in r["b"]],
                            [(float(p) / mu, float(p) * float(q)) for p, q in r["a"]]))
                break
        return out

    def binance(self, kind, base):
        out = []
        for pre in ("", "1000", "1000000"):
            n = pre + base + "USDT"
            url = (f"https://fapi.binance.com/fapi/v1/depth?symbol={n}&limit=1000" if kind == "perp"
                   else f"https://api.binance.com/api/v3/depth?symbol={n}&limit=1000")
            j = http(url)
            if j and j.get("bids") and j.get("asks"):
                mu = int(pre) if pre else 1
                out.append((n, [(float(p) / mu, float(p) * float(q)) for p, q in j["bids"]],
                            [(float(p) / mu, float(p) * float(q)) for p, q in j["asks"]]))
        return out

    def okx(self, kind, base):
        inst = f"{base}-USDT-SWAP" if kind == "perp" else f"{base}-USDT"
        ct = self.okx_ct.get(inst, 0) if kind == "perp" else 1.0
        if kind == "perp" and not ct:
            return []
        j = http(f"https://www.okx.com/api/v5/market/books?instId={inst}&sz=400") or {}
        d = (j.get("data") or [{}])[0]
        if not d.get("bids") or not d.get("asks"):
            return []
        return [(inst, [(float(x[0]), float(x[0]) * float(x[1]) * ct) for x in d["bids"]],
                 [(float(x[0]), float(x[0]) * float(x[1]) * ct) for x in d["asks"]])]

    def bitget(self, base):
        out = []
        for pre in ("", "1000"):
            n = pre + base + "USDT"
            j = http(f"https://api.bitget.com/api/v2/mix/market/merge-depth?symbol={n}&productType=usdt-futures&limit=max") or {}
            d = j.get("data") or {}
            if d.get("bids") and d.get("asks"):
                mu = int(pre) if pre else 1
                out.append((n, [(float(p) / mu, float(p) * float(q)) for p, q in d["bids"]],
                            [(float(p) / mu, float(p) * float(q)) for p, q in d["asks"]]))
        return out

    def gate(self, base):
        out = []
        for pre in ("", "1000"):
            n = f"{pre}{base}_USDT"
            qm = self.gate_qm.get(n)
            if not qm:
                continue
            j = http(f"https://api.gateio.ws/api/v4/futures/usdt/order_book?contract={n}&limit=300") or {}
            if j.get("bids") and j.get("asks"):
                mu = int(pre) if pre else 1
                out.append((n, [(float(x["p"]) / mu, float(x["p"]) * float(x["s"]) * qm) for x in j["bids"]],
                            [(float(x["p"]) / mu, float(x["p"]) * float(x["s"]) * qm) for x in j["asks"]]))
        return out

    def hl(self, base):
        out = []
        for n, mu in ((base, 1), ("k" + base, 1000)):
            j = http("https://api.hyperliquid.xyz/info", {"type": "l2Book", "coin": n})
            lv = (j or {}).get("levels") if isinstance(j, dict) else None
            if lv and len(lv) == 2 and lv[0] and lv[1]:
                out.append((n, [(float(x["px"]) / mu, float(x["px"]) * float(x["sz"])) for x in lv[0]],
                            [(float(x["px"]) / mu, float(x["px"]) * float(x["sz"])) for x in lv[1]]))
        return out

    def upbit(self, base):
        k = self.krw.get("upbit")
        if not k:
            return []
        j = http(f"https://api.upbit.com/v1/orderbook?markets=KRW-{base}")
        if not j or not isinstance(j, list):
            return []
        u = j[0].get("orderbook_units") or []
        return [("KRW-" + base, [(x["bid_price"] / k, x["bid_price"] * x["bid_size"] / k) for x in u],
                 [(x["ask_price"] / k, x["ask_price"] * x["ask_size"] / k) for x in u])]

    def bithumb(self, base):
        k = self.krw.get("bithumb")
        if not k:
            return []
        j = http(f"https://api.bithumb.com/public/orderbook/{base}_KRW?count=30") or {}
        d = j.get("data") if j.get("status") == "0000" else None
        if not d or not d.get("bids") or not d.get("asks"):
            return []
        f = lambda xs: [(float(x["price"]) / k, float(x["price"]) * float(x["quantity"]) / k) for x in xs]
        return [(base + "_KRW", f(d["bids"]), f(d["asks"]))]

    def dex(self, base, ref):
        j = http(f"https://api.dexscreener.com/latest/dex/search?q={urllib.parse.quote(base)}", gap=0.25) or {}
        best = None
        for p in j.get("pairs") or []:
            if (p.get("baseToken") or {}).get("symbol", "").upper() != base:
                continue
            liq = float((p.get("liquidity") or {}).get("usd") or 0)
            px = float(p.get("priceUsd") or 0)
            if px > 0 and liq > 0 and abs(px / ref - 1) <= 0.03 and (not best or liq > best[1]):
                best = (f"{p.get('chainId')}:{p.get('dexId')}", liq, px)
        if not best:
            return None
        d = 0.0025 * best[1] / 2
        return {"name": best[0], "mid": best[2], "hs": 0.0, "bid": d, "ask": d, "liq": best[1]}


def snap_coin(V, r, ref_mid):
    """All venues for one Bybit perp. ref_mid = Bybit perp mid per token."""
    sym = r["symbol"]
    base, _ = split_mult(sym)
    raw = {"bybit_perp": V.bybit("linear", sym, base), "bybit_spot": V.bybit("spot", sym, base),
           "binance_perp": V.binance("perp", base), "binance_spot": V.binance("spot", base),
           "okx_perp": V.okx("perp", base), "okx_spot": V.okx("spot", base), "bitget_perp": V.bitget(base),
           "gate_perp": V.gate(base), "hl_perp": V.hl(base), "upbit": V.upbit(base), "bithumb": V.bithumb(base)}
    out, why = {}, {}
    if ref_mid is None:
        bp = raw["bybit_perp"]
        ref = depth_of(bp[0][1], bp[0][2]) if bp else None
        ref_mid = ref["mid"] if ref else None
    if not ref_mid:
        return {}, {"_": "no bybit mid"}
    for v, cands in raw.items():
        tol = 0.06 if v in ("upbit", "bithumb") else 0.03
        best = None
        for name, b, a in cands:
            d = depth_of(b, a)
            if not d:
                continue
            if abs(d["mid"] / ref_mid - 1) > tol:
                why[v] = f"{name} price off {d['mid'] / ref_mid - 1:+.1%}"
                continue
            d["name"] = name
            if not best or d["ask"] + d["bid"] > best["ask"] + best["bid"]:
                best = d
        if best:
            out[v] = best
            why.pop(v, None)
        elif v not in why:
            why[v] = "not listed"
    dx = V.dex(base, ref_mid)
    if dx:
        out["dex"] = dx
    else:
        why["dex"] = "no matching pair"
    return out, why


def cmd_xbooks(a):
    u = json.load(open(os.path.join(a.dir, "universe.json")))
    u = [r for r in u if r["symbol"] != "BTCUSDT"]
    if a.probe:
        u = u[:3]
    V = Venues()
    print("setup:", V.setup(), flush=True)
    path = os.path.join(a.dir, "xbooks.json")
    rounds = json.load(open(path)) if (os.path.exists(path) and not a.probe and a.append) else []
    for rd in range(1 if a.probe else a.repeat):
        t0 = time.time()
        snap = {}
        for i, r in enumerate(u, 1):
            out, why = snap_coin(V, r, None)
            snap[r["symbol"]] = out
            if a.probe:
                print(f"\n{r['symbol']}")
                for v, d in sorted(out.items()):
                    print(f"  {v:<13} {d['name']:<22} mid {d['mid']:.6g} half spread {d['hs']*100:.3f}% "
                          f"depth bid ${d['bid']:,.0f} ask ${d['ask']:,.0f}")
                for v, w in sorted(why.items()):
                    print(f"  {v:<13} -- {w}")
            elif i % 25 == 0:
                print(f"  round {rd + 1}: {i}/{len(u)} coins ({time.time() - t0:.0f}s)", flush=True)
        rounds.append({"t": int(time.time()), "books": snap})
        if not a.probe:
            json.dump(rounds, open(path + ".tmp", "w"))
            os.replace(path + ".tmp", path)
            print(f"round {rd + 1} saved ({len(rounds)} rounds in file, {time.time() - t0:.0f}s)", flush=True)
            if rd + 1 < a.repeat:
                time.sleep(max(0, a.every - (time.time() - t0)))
    print("xbooks done" if not a.probe else "\nprobe done", flush=True)
    return 0


# ---------------- study ----------------
def median_books(rounds):
    """{sym: {venue: {hs, bid, ask}}} = per venue the median across rounds (a venue missing in a round counts 0)."""
    syms = set()
    for rd in rounds:
        syms |= set(rd["books"])
    out = {}
    for s in syms:
        vs = set()
        for rd in rounds:
            vs |= set(rd["books"].get(s, {}))
        out[s] = {}
        for v in vs:
            rows = [rd["books"].get(s, {}).get(v) for rd in rounds]
            got = [x for x in rows if x]
            if not got:
                continue
            out[s][v] = {"hs": stt.median(x["hs"] for x in got),
                         "bid": stt.median((x or {}).get("bid", 0) for x in rows),
                         "ask": stt.median((x or {}).get("ask", 0) for x in rows)}
    return out


def leg_cost(x, d, hs, fee, tail_turn):
    """Cost fraction for buying/selling $x on one venue with depth d (already divided by book-mult)."""
    if x <= 0:
        return 0.0
    if d > 0 and x <= d:
        imp = 0.0025 * x / d
    else:
        imp = 0.0025 + 0.10 * math.sqrt(max(x - max(d, 0), 0) / max(tail_turn, 1))
    return fee + hs + min(imp, 0.05)


def alloc(book, venues, a):
    """Venue parts in proportion to ask depth. -> (weights {v: w}, total ask depth, perp share)."""
    ok = {v: book[v] for v in venues if v in book and book[v]["ask"] > 0}
    tot = sum(x["ask"] for x in ok.values())
    if tot <= 0:
        return {}, 0.0, 0.0
    w = {v: x["ask"] / tot for v, x in ok.items()}
    return w, tot, sum(wv for v, wv in w.items() if v in PERPS)


def trade_cost(X, book, w, turn60, a):
    """Round-trip cost fraction (entry on asks, exit on bids) of $X split by weights w."""
    by_d = book.get("bybit_perp", {}).get("ask", 0) or 1
    c = 0.0
    for v, wv in w.items():
        x = X * wv
        tail = 24 * turn60 * max(book[v]["ask"] / by_d, 0.05)
        c += wv * (leg_cost(x, book[v]["ask"] / a.book_mult, max(a.min_half_spread, book[v]["hs"]), FEES[v], tail)
                   + leg_cost(x, book[v]["bid"] / a.book_mult, max(a.min_half_spread, book[v]["hs"]), FEES[v], tail))
    return c


def load_trades(a, hold):
    """Signals of the chosen family with entry, exit and the minute path (open, low) over the hold."""
    u = json.load(open(os.path.join(a.dir, "universe.json")))
    sigs = []
    for r in u:
        if r["symbol"] == "BTCUSDT":
            continue
        p = os.path.join(a.dir, "bars", r["symbol"] + ".csv.gz")
        if not os.path.exists(p):
            continue
        bars = flush.read_bars(p)
        if len(bars) < 200:
            continue
        s, t, o = flush.find_signals(bars, [a.k], [a.move / 100], r["symbol"])
        idx = {tt: j for j, tt in enumerate(t)}
        busy = 0
        for x in sorted(s, key=lambda x: x["t"]):
            if x["r"] >= 0 or x["vr"] < a.vol or x["t"] + M < busy:
                continue
            j = idx.get(x["t"] + M)
            if j is None or j + hold >= len(bars) or bars[j + hold][0] != bars[j][0] + hold * M:
                continue
            path = [(bars[m][1], bars[m][3]) for m in range(j, j + hold)]
            sigs.append({"sym": r["symbol"], "t": bars[j][0], "t_out": bars[j][0] + hold * M, "entry": bars[j][1],
                         "exit": bars[j + hold][1], "path": path, "turn60": x["turn60"], "r": x["r"]})
            busy = bars[j][0] + hold * M
    sigs.sort(key=lambda x: x["t"])
    return sigs, {x["symbol"]: x["turn24h"] for x in u}


def simulate(sigs, books, venues, nav, lev, stop, a):
    """Fixed-NAV run. Returns trade rows and stats."""
    open_, rows = [], []
    for s in sigs:
        open_ = [o for o in open_ if o[0] > s["t"]]
        b = books.get(s["sym"])
        if not b:
            continue
        w, dtot, fp = alloc(b, venues, a)
        if not w:
            continue
        by_d = b.get("bybit_perp", {}).get("ask", 0) or dtot
        size_mkt = min(dtot, a.turn_cap * s["turn60"] * dtot / by_d)
        mpd = fp / lev + (1 - fp)  # margin per $ notional
        room = min(nav / a.slots, nav - sum(o[1] for o in open_))
        X = min(size_mkt, room / mpd if mpd > 0 else size_mkt)
        if X < 50:
            continue
        cost = trade_cost(X, b, w, s["turn60"], a)
        e = s["entry"]
        liq_px = e * (1 - 1 / lev + 0.005) if lev > 1 else 0
        stop_px = e * (1 - stop) if stop else 0
        out_px, how = s["exit"], "hold"
        for o_, l_ in s["path"]:
            if stop and l_ <= stop_px:
                out_px, how = min(stop_px, o_) * (1 - a.stop_slip), "stop"
                break
            if lev > 1 and l_ <= liq_px:
                how = "liq"
                break
        if how == "liq":  # perp part loses its margin; spot part rides to the exit
            gross = fp * (-1 / lev) + (1 - fp) * (s["exit"] / e - 1)
        else:
            gross = out_px / e - 1
        net = gross - cost
        open_.append((s["t_out"] if how == "hold" else s["t"] + M, X * mpd))
        rows.append({"sym": s["sym"], "t": s["t"], "size": X, "net": net, "usd": X * net, "how": how,
                     "capped": room / mpd < size_mkt if mpd > 0 else False, "r": s["r"]})
    return rows


def stats(rows, days, t_mid, nav):
    if not rows:
        return None
    usd = [r["usd"] for r in rows]
    eq = peak = dd = 0.0
    for x in usd:
        eq += x
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    byday = {}
    for r in rows:
        byday[r["t"] // 86400] = byday.get(r["t"] // 86400, 0) + r["usd"]
    tot_sz = sum(r["size"] for r in rows)
    return {"n": len(rows), "usd_d": sum(usd) / days, "mean": sum(usd) / tot_sz if tot_sz else 0,
            "win": sum(1 for x in usd if x > 0) / len(usd), "dd": dd, "dd_pct": dd / nav,
            "worst_day": min(byday.values()), "liq": sum(r["how"] == "liq" for r in rows),
            "stops": sum(r["how"] == "stop" for r in rows),
            "h1": sum(r["usd"] for r in rows if r["t"] < t_mid) / (days / 2),
            "h2": sum(r["usd"] for r in rows if r["t"] >= t_mid) / (days / 2),
            "med_size": sorted(r["size"] for r in rows)[len(rows) // 2],
            "capped": sum(r["capped"] for r in rows) / len(rows)}


def cmd_lev(a):
    rounds = json.load(open(os.path.join(a.dir, "xbooks.json")))
    books = median_books(rounds)
    print(f"DUMP-BUY across venues: k{a.k} flush down >= {a.move:g}%, volume >= {a.vol:g}x, buy next-minute open, "
          f"one position per coin; books = median of {len(rounds)} snapshot rounds "
          f"({time.strftime('%m-%d %H:%M', time.gmtime(rounds[0]['t']))}..{time.strftime('%m-%d %H:%M', time.gmtime(rounds[-1]['t']))} UTC), "
          f"depth / {a.book_mult:g}; margin per trade <= NAV/{a.slots:g}; stop slip {a.stop_slip*100:g}%; fixed NAV\n")
    print("VENUE COVERAGE (coins found / median depth within 0.5% per side, ask)")
    for v in PERPS + SPOTS + ["dex"]:
        ds = [b[v]["ask"] for b in books.values() if v in b]
        print(f"  {v:<13} {len(ds):4d} coins  median ${stt.median(ds) if ds else 0:>10,.0f}  fee {FEES[v]*100:.3f}%")
    for hold in [int(h) for h in a.holds.split(",")]:
        sigs, tv = load_trades(a, hold)
        if not sigs:
            print(f"\nhold {hold}m: no trades (bars?)")
            continue
        t0, t1 = sigs[0]["t"], sigs[-1]["t"]
        days, t_mid = max(1.0, (t1 - t0) / 86400), t0 + (t1 - t0) / 2
        print(f"\n=== HOLD {hold} min: {len(sigs)} signals on {len({s['sym'] for s in sigs})} coins over {days:.1f} days ===")
        sc = [s["sym"] for s in sigs]
        print("  depth per trade (sum of ask depth over the set's venues, median over trades) and x Bybit:")
        for name, vs in SETS:
            d = [alloc(books.get(s, {}), vs, a)[1] for s in sc]
            dby = [alloc(books.get(s, {}), ["bybit_perp"], a)[1] for s in sc]
            ratio = [x / y for x, y in zip(d, dby) if y > 0]
            print(f"    {name:<20} median ${stt.median(d):>9,.0f}  x{stt.median(ratio) if ratio else 0:4.1f} Bybit")
        best = None
        for name, vs in SETS:
            print(f"\n  {name}")
            print(f"    {'NAV':>8} {'lev':>3} {'stop':>4}  {'n':>4} {'$/day':>8} {'mean':>6} {'win':>4} "
                  f"{'maxDD $':>9} {'DD%':>5} {'worst day':>9} {'liq':>3} {'stop':>4} {'H1 $/d':>7} {'H2 $/d':>7} "
                  f"{'med size':>8} {'capped':>6}")
            for nav in (10000.0, 300000.0):
                for lev in (1, 2, 3):
                    for stop in (0.0, 0.05, 0.10):
                        rows = simulate(sigs, books, vs, nav, lev, stop, a)
                        st = stats(rows, days, t_mid, nav)
                        if not st:
                            continue
                        print(f"    ${nav:>7,.0f} {lev:>2}x {('-' if not stop else f'{stop*100:.0f}%'):>4}  {st['n']:4d} "
                              f"{st['usd_d']:8,.0f} {st['mean']*100:+5.2f}% {st['win']*100:3.0f}% {st['dd']:9,.0f} "
                              f"{st['dd_pct']*100:4.1f}% {st['worst_day']:9,.0f} {st['liq']:3d} {st['stops']:4d} "
                              f"{st['h1']:7,.0f} {st['h2']:7,.0f} {st['med_size']:8,.0f} {st['capped']*100:5.0f}%")
                        if not best or st["usd_d"] > best[0]["usd_d"]:
                            best = (st, rows, f"{name} ${nav:,.0f} {lev}x stop {stop*100:.0f}%")
        st, rows, lab = best
        print(f"\n  biggest row (hold {hold}): {lab}  ${st['usd_d']:,.0f}/d")
        by = {}
        for r in rows:
            by[r["sym"]] = by.get(r["sym"], 0) + r["usd"]
        top = sorted(by.items(), key=lambda x: -x[1])[:5]
        print(f"    top 5 coins: {', '.join(f'{s} ${v:,.0f}' for s, v in top)} of ${sum(by.values()):,.0f}")
        print("    worst 10 trades:")
        for r in sorted(rows, key=lambda r: r["usd"])[:10]:
            print(f"      {time.strftime('%Y-%m-%d %H:%M', time.gmtime(r['t']))} {r['sym']:<16} flush {r['r']*100:+6.1f}% "
                  f"net {r['net']*100:+7.2f}% ${r['usd']:>9,.0f} size ${r['size']:,.0f} {r['how']}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("xbooks")
    p.add_argument("--dir", default="/tmp/ff")
    p.add_argument("--probe", action="store_true")
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--every", type=float, default=600)
    p.add_argument("--append", action="store_true", help="add rounds to an existing xbooks.json")
    p = sp.add_parser("lev")
    p.add_argument("--dir", default="/tmp/ff")
    p.add_argument("--k", type=int, default=3)
    p.add_argument("--move", type=float, default=8)
    p.add_argument("--vol", type=float, default=3)
    p.add_argument("--holds", default="15,60")
    p.add_argument("--turn-cap", type=float, default=0.02)
    p.add_argument("--book-mult", type=float, default=2.0)
    p.add_argument("--min-half-spread", type=float, default=0.0002)
    p.add_argument("--slots", type=float, default=2)
    p.add_argument("--stop-slip", type=float, default=0.003)
    a = ap.parse_args(argv)
    return {"xbooks": cmd_xbooks, "lev": cmd_lev}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
