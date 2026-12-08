"""Perp-spot gap reversion + cross-venue gap study, step 1: 1-minute bars, funding and order books (read only).

Question (Jerome, 12-07): much of the carry paper book's P&L came from the perp-vs-spot gap moving, not funding.
Can wide gaps between a perp and its spot (same venue), or between venues (perp/perp, spot/spot, perp/spot), be
predicted to close and traded at real cost? This script only collects; study.py does the backtest.

Venues: Bybit, Binance, OKX, Gate, Bitget, spot + USDT perps + MEXC spot + perps (12-08, Jerome has an account; KuCoin keeps too little 1m history).
Universe: USDT markets with 24 h volume >= --min-qvol whose base has >= 2 such markets across the venues.

    python fetch.py probe                                    # one symbol per market: bars, funding, book parsed
    python fetch.py bars  --out /tmp/br --days 14            # 1m bars + funding per market (resumable)
    python fetch.py books --out /tmp/br [--repeat 6 --every 600]   # order book snapshots, appended

Files: <out>/universe.json (markets kept, fee, ticker bid/ask, borrowable flags), <out>/bars/<market>/<symbol>.json.gz
  {"m", "s", "base", "t0": first minute (s), "c": [close|null per minute], "q": [USD volume per minute],
   "fund": [[ts_s, rate], ...] (perps)}
and <out>/books.jsonl.gz (one line per market per snapshot: {"m","s","base","ts","b":[[p,q_base]],"a":[[p,q_base]]},
levels within 3% of mid). Stdlib only, no keys, places no orders. Bybit blocks US IPs: run from syd/sin.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "cexwash"))
import tapes  # noqa: E402  (venue lists, bulk tickers, http get with retries)
from tapes import f, get  # noqa: E402

MIN = 60
GATE_MAX_PTS = 9900   # Gate: "Maximum 10000 points ago are allowed" for 1m candles (margin for clock drift)
MARKETS = ["bybit_spot", "bybit_perp", "binance_spot", "binance_perp", "okx_spot", "okx_perp",
           "gate_spot", "gate_perp", "bitget_spot", "bitget_perp", "mexc_spot", "mexc_perp"]
RPS = {"bybit": 8.0, "binance": 6.0, "okx": 8.0, "gate": 7.0, "bitget": 8.0, "mexc": 5.0}


class Pacer:
    def __init__(self, rps):
        self.gap, self.last, self.lock = 1.0 / rps, 0.0, threading.Lock()

    def wait(self):
        with self.lock:
            w = self.last + self.gap - time.time()
            if w > 0:
                time.sleep(w)
            self.last = time.time()


# ------------------------------------------------------------------ 1m bars: each returns {minute_ts_s: (close, usd_vol)}
def bars_bybit(m, t0, t1, pace):
    cat = "spot" if m["m"].endswith("spot") else "linear"
    out, end = {}, int(t1 * 1000)
    while end > t0 * 1000:
        pace.wait()
        d = get("https://api.bybit.com/v5/market/kline", {"category": cat, "symbol": m["s"], "interval": 1,
                                                          "start": int(t0 * 1000), "end": end, "limit": 1000}, tag=m["m"]) or {}
        rows = (d.get("result") or {}).get("list") or []
        for r in rows:
            out[int(r[0]) // 1000] = (f(r[4]), f(r[6]))
        if len(rows) < 1000:
            break
        end = min(int(r[0]) for r in rows) - 1
    return out


def bars_binance(m, t0, t1, pace):
    host, path = (("https://api.binance.com", "/api/v3/klines") if m["m"].endswith("spot")
                  else ("https://fapi.binance.com", "/fapi/v1/klines"))
    out, start = {}, int(t0 * 1000)
    while start < t1 * 1000:
        pace.wait()
        rows = get(host + path, {"symbol": m["s"], "interval": "1m", "startTime": start, "endTime": int(t1 * 1000),
                                 "limit": 1000}, tag=m["m"]) or []
        if not isinstance(rows, list):
            break
        for r in rows:
            out[int(r[0]) // 1000] = (f(r[4]), f(r[7]))
        if len(rows) < 1000:
            break
        start = int(rows[-1][0]) + 60_000
    return out


def bars_okx(m, t0, t1, pace):
    out, after = {}, int(t1 * 1000)
    while after > t0 * 1000:
        pace.wait()
        d = get("https://www.okx.com/api/v5/market/history-candles", {"instId": m["s"], "bar": "1m", "after": after,
                                                                       "limit": 100}, tag=m["m"]) or {}
        rows = d.get("data") or []
        for r in rows:
            # [ts, o, h, l, c, vol, volCcy, volCcyQuote, confirm]; volCcyQuote = quote (USDT) on spot and swap
            out[int(r[0]) // 1000] = (f(r[4]), f(r[7]) if len(r) > 7 else f(r[6]))
        if len(rows) < 100:
            break
        after = min(int(r[0]) for r in rows)
    return {k: v for k, v in out.items() if k >= t0}


def bars_gate(m, t0, t1, pace):
    spot = m["m"].endswith("spot")
    # Gate serves only the last 10,000 1m points (~6.9 days): older minutes stay empty (null) in the file
    out, a = {}, max(int(t0), int(time.time() // MIN * MIN) - GATE_MAX_PTS * MIN)
    step = 999 * MIN   # spot: 1000 points per call; futures allows 2000, 1000 keeps one code path
    while a < t1:
        b = min(int(t1), a + step)
        pace.wait()
        if spot:
            rows = get("https://api.gateio.ws/api/v4/spot/candlesticks", {"currency_pair": m["s"], "interval": "1m",
                                                                         "from": a, "to": b}, tag=m["m"]) or []
            for r in rows if isinstance(rows, list) else []:
                out[int(r[0])] = (f(r[2]), f(r[1]))           # [t, quote_vol, close, high, low, open, base_vol, closed]
        else:
            rows = get("https://api.gateio.ws/api/v4/futures/usdt/candlesticks", {"contract": m["s"], "interval": "1m",
                                                                                  "from": a, "to": b}, tag=m["m"]) or []
            for r in rows if isinstance(rows, list) else []:
                if isinstance(r, dict):
                    c, qv = f(r.get("c")), f(r.get("sum"))
                    if not qv and c:   # 'sum' is often 0/missing: contracts x multiplier x close
                        qv = abs(f(r.get("v")) or 0) * m.get("mult", 1.0) * c
                    out[int(r["t"])] = (c, qv)
        a = b + MIN
    return out


def bars_mexc(m, t0, t1, pace):
    """MEXC spot /api/v3/klines (1000/call) or contract kline Min1 (2000/call, 'amount' = USDT turnover)."""
    out = {}
    if m["m"].endswith("spot"):
        a = int(t0)
        while a < t1:
            b = min(int(t1), a + 999 * MIN)
            pace.wait()
            rows = get("https://api.mexc.com/api/v3/klines", {"symbol": m["s"], "interval": "1m", "startTime": a * 1000,
                                                              "endTime": b * 1000 + 59_999, "limit": 1000}, tag=m["m"]) or []
            for r in rows if isinstance(rows, list) else []:
                out[int(r[0]) // 1000] = (f(r[4]), f(r[7]))   # [open_t, o, h, l, c, base_vol, close_t, quote_vol]
            a = b + MIN
    else:
        a = int(t0)
        while a < t1:
            b = min(int(t1), a + 1999 * MIN)
            pace.wait()
            d = (get(f"https://contract.mexc.com/api/v1/contract/kline/{m['s']}", {"interval": "Min1", "start": a, "end": b},
                     tag=m["m"]) or {}).get("data") or {}
            ts, cl, am, vo = d.get("time") or [], d.get("close") or [], d.get("amount") or [], d.get("vol") or []
            for i, t in enumerate(ts):
                c = f(cl[i]) if i < len(cl) else None
                q = f(am[i]) if i < len(am) else None
                if not q and c and i < len(vo):
                    q = abs(f(vo[i]) or 0) * m.get("mult", 1.0) * c
                out[int(t)] = (c, q)
            a = b + MIN
    return {k: v for k, v in out.items() if t0 <= k < t1}


def bars_bitget(m, t0, t1, pace):
    spot = m["m"].endswith("spot")
    url = ("https://api.bitget.com/api/v2/spot/market/history-candles" if spot
           else "https://api.bitget.com/api/v2/mix/market/history-candles")
    out, end = {}, int(t1 * 1000)
    while end > t0 * 1000:
        pace.wait()
        p = {"symbol": m["s"], "granularity": "1min" if spot else "1m", "endTime": end, "limit": 200}
        if not spot:
            p["productType"] = "USDT-FUTURES"
        d = get(url, p, tag=m["m"]) or {}
        rows = d.get("data") or []
        for r in rows:
            # spot [ts,o,h,l,c,baseVol,usdtVol,quoteVol]; mix [ts,o,h,l,c,baseVol,quoteVol]
            out[int(r[0]) // 1000] = (f(r[4]), f(r[6]))
        if len(rows) < 200:
            break
        end = min(int(r[0]) for r in rows) - 1
    return {k: v for k, v in out.items() if k >= t0}


# ------------------------------------------------------------------ funding settlements: [(ts_s, rate)]
def fund_bybit(m, t0, t1, pace):
    out, end = [], int(t1 * 1000)
    while end > t0 * 1000:
        pace.wait()
        d = get("https://api.bybit.com/v5/market/funding/history", {"category": "linear", "symbol": m["s"],
                                                                    "endTime": end, "limit": 200}, tag=m["m"]) or {}
        rows = (d.get("result") or {}).get("list") or []
        out += [(int(r["fundingRateTimestamp"]) // 1000, f(r["fundingRate"])) for r in rows]
        if len(rows) < 200:
            break
        end = min(int(r["fundingRateTimestamp"]) for r in rows) - 1
    return out


def fund_binance(m, t0, t1, pace):
    pace.wait()
    rows = get("https://fapi.binance.com/fapi/v1/fundingRate", {"symbol": m["s"], "startTime": int(t0 * 1000),
                                                               "endTime": int(t1 * 1000), "limit": 1000}, tag=m["m"]) or []
    return [(int(r["fundingTime"]) // 1000, f(r["fundingRate"])) for r in rows if isinstance(r, dict)]


def fund_okx(m, t0, t1, pace):
    out, after = [], int(t1 * 1000)
    for _ in range(30):
        pace.wait()
        d = get("https://www.okx.com/api/v5/public/funding-rate-history", {"instId": m["s"], "after": after,
                                                                            "limit": 100}, tag=m["m"]) or {}
        rows = d.get("data") or []
        out += [(int(r["fundingTime"]) // 1000, f(r.get("realizedRate") or r.get("fundingRate"))) for r in rows]
        if len(rows) < 100 or min(int(r["fundingTime"]) for r in rows) < t0 * 1000:
            break
        after = min(int(r["fundingTime"]) for r in rows)
    return out


def fund_gate(m, t0, t1, pace):
    pace.wait()
    rows = get("https://api.gateio.ws/api/v4/futures/usdt/funding_rate", {"contract": m["s"], "limit": 1000,
                                                                          "from": int(t0), "to": int(t1)}, tag=m["m"]) or []
    return [(int(r["t"]), f(r["r"])) for r in rows if isinstance(r, dict)]


def fund_bitget(m, t0, t1, pace):
    out = []
    for page in range(1, 20):
        pace.wait()
        d = get("https://api.bitget.com/api/v2/mix/market/history-fund-rate", {"symbol": m["s"], "productType": "USDT-FUTURES",
                                                                              "pageSize": 100, "pageNo": page}, tag=m["m"]) or {}
        rows = d.get("data") or []
        out += [(int(r["fundingTime"]) // 1000, f(r["fundingRate"])) for r in rows]
        if len(rows) < 100 or min(int(r["fundingTime"]) for r in rows) < t0 * 1000:
            break
    return out


def fund_mexc(m, t0, t1, pace):
    out = []
    for page in range(1, 30):
        pace.wait()
        d = (get("https://contract.mexc.com/api/v1/contract/funding_rate/history", {"symbol": m["s"], "page_num": page,
                                                                                    "page_size": 100}, tag=m["m"]) or {}).get("data") or {}
        rows = d.get("resultList") or []
        out += [(int(r["settleTime"]) // 1000, f(r.get("fundingRate"))) for r in rows if isinstance(r, dict) and r.get("settleTime")]
        if len(rows) < 100 or min(int(r["settleTime"]) for r in rows) < t0 * 1000 or page >= (d.get("totalPage") or 1):
            break
    return out


# ------------------------------------------------------------------ order books: (bids, asks) as [(price, qty_base)]
def _pairs(rows, mult=1.0):
    out = []
    for r in rows or []:
        if isinstance(r, dict):
            p, q = f(r.get("p")), f(r.get("s"))
        else:
            p, q = f(r[0]), f(r[1])
        if p and q:
            out.append((p, abs(q) * mult))
    return out


def book(m, pace):
    v, spot = m["m"].split("_")[0], m["m"].endswith("spot")
    pace.wait()
    if v == "bybit":
        d = (get("https://api.bybit.com/v5/market/orderbook", {"category": "spot" if spot else "linear", "symbol": m["s"],
                                                             "limit": 200 if spot else 500}, tag=m["m"]) or {}).get("result") or {}
        return _pairs(d.get("b")), _pairs(d.get("a"))
    if v == "binance":
        host, path = ("https://api.binance.com", "/api/v3/depth") if spot else ("https://fapi.binance.com", "/fapi/v1/depth")
        d = get(host + path, {"symbol": m["s"], "limit": 500}, tag=m["m"]) or {}
        return _pairs(d.get("bids")), _pairs(d.get("asks"))
    if v == "okx":
        d = ((get("https://www.okx.com/api/v5/market/books", {"instId": m["s"], "sz": 400}, tag=m["m"]) or {}).get("data") or [{}])[0]
        return _pairs(d.get("bids"), m.get("mult", 1.0)), _pairs(d.get("asks"), m.get("mult", 1.0))
    if v == "gate":
        if spot:
            d = get("https://api.gateio.ws/api/v4/spot/order_book", {"currency_pair": m["s"], "limit": 200}, tag=m["m"]) or {}
        else:
            d = get("https://api.gateio.ws/api/v4/futures/usdt/order_book", {"contract": m["s"], "limit": 200}, tag=m["m"]) or {}
        mult = 1.0 if spot else m.get("mult", 1.0)
        return _pairs(d.get("bids"), mult), _pairs(d.get("asks"), mult)
    if v == "mexc":
        if spot:
            d = get("https://api.mexc.com/api/v3/depth", {"symbol": m["s"], "limit": 1000}, tag=m["m"]) or {}
        else:
            d = (get(f"https://contract.mexc.com/api/v1/contract/depth/{m['s']}", {"limit": 500}, tag=m["m"]) or {}).get("data") or {}
        mult = 1.0 if spot else m.get("mult", 1.0)
        return _pairs(d.get("bids"), mult), _pairs(d.get("asks"), mult)
    if v == "bitget":
        if spot:
            d = (get("https://api.bitget.com/api/v2/spot/market/orderbook", {"symbol": m["s"], "limit": 150}, tag=m["m"]) or {}).get("data") or {}
        else:
            d = (get("https://api.bitget.com/api/v2/mix/market/merge-depth", {"symbol": m["s"], "productType": "USDT-FUTURES",
                                                                             "limit": "max"}, tag=m["m"]) or {}).get("data") or {}
        return _pairs(d.get("bids")), _pairs(d.get("asks"))
    return [], []


BARS = {"bybit": bars_bybit, "binance": bars_binance, "okx": bars_okx, "gate": bars_gate, "bitget": bars_bitget,
        "mexc": bars_mexc}
FUND = {"bybit": fund_bybit, "binance": fund_binance, "okx": fund_okx, "gate": fund_gate, "bitget": fund_bitget,
        "mexc": fund_mexc}


def borrowable():
    """{venue: set(base)} spot-margin borrowable now, from public endpoints (Bybit, Gate; others unknown)."""
    out = {}
    d = get("https://api.bybit.com/v5/spot-margin-trade/data", tag="bybit_borrow") or {}
    vip = ((d.get("result") or {}).get("vipCoinList") or [])
    out["bybit"] = sorted({c.get("currency") for c in (vip[0].get("list", []) if vip else []) if c.get("borrowable")})
    g = get("https://api.gateio.ws/api/v4/margin/uni/currency_pairs", tag="gate_borrow") or []
    out["gate"] = sorted({str(x.get("currency_pair", "")).split("_")[0] for x in g if isinstance(x, dict)
                          and str(x.get("currency_pair", "")).endswith("_USDT")})
    return out


def tickers_retry(mk, ms, tries=4):
    """bulk tickers, retried while fewer than half the markets carry a 24 h volume (a failed bulk call returns {})."""
    tk = {}
    for k in range(tries):
        tk = mk.tickers() or {}
        if sum(1 for m in ms if (tk.get(m["s"]) or (None, None, None))[2]) >= len(ms) / 2:
            return tk
        print(f"  {mk.name}: tickers carry volume for {sum(1 for m in ms if (tk.get(m['s']) or (None, None, None))[2])}/{len(ms)} "
              f"markets, retry {k + 1} | {tapes.LAST_ERR.get(mk.name, '')}", flush=True)
        time.sleep(5 * (k + 1))
    return tk


def universe(min_qvol, only=None):
    names = only or MARKETS
    rows = []
    for n in names:
        mk = tapes.REG[n]
        ms = mk.markets()
        tk = tickers_retry(mk, ms)
        for m in ms:
            if m.get("quote") != "USDT" or not m.get("base"):
                continue
            bid, ask, qv = tk.get(m["s"], (None, None, None))
            rows.append({"m": n, "s": m["s"], "base": m["base"].upper(), "mult": m.get("mult", 1.0), "fee": mk.fee,
                         "bid": bid, "ask": ask, "qv": qv})
        print(f"  {n}: {len(ms)} markets, {sum(1 for r in rows if r['m'] == n)} USDT", flush=True)
    keep = [r for r in rows if (r["qv"] or 0) >= min_qvol]
    cnt = {}
    for r in keep:
        cnt[r["base"]] = cnt.get(r["base"], 0) + 1
    keep = [r for r in keep if cnt[r["base"]] >= 2]
    return keep


def fname(out, m):
    return os.path.join(out, "bars", m["m"], m["s"].replace("/", "_") + ".json.gz")


def fetch_market(m, t0, t1, pace, out):
    v = m["m"].split("_")[0]
    tapes.LAST_ERR.pop(m["m"], None)
    raw = BARS[v](m, t0, t1, pace)
    n = int((t1 - t0) // MIN)
    c, q = [None] * n, [0.0] * n
    for ts, (cl, qv) in raw.items():
        i = int((ts - t0) // MIN)
        if 0 <= i < n and cl:
            c[i], q[i] = cl, round(qv or 0.0, 2)
    rec = {"m": m["m"], "s": m["s"], "base": m["base"], "t0": int(t0), "c": c, "q": q}
    if m["m"].endswith("perp"):
        fu = FUND[v](m, t0 - 86400, t1, pace)
        rec["fund"] = sorted({(int(t), r) for t, r in fu if r is not None and t0 - 86400 <= t <= t1})
    e = tapes.LAST_ERR.get(m["m"], "")
    if any(k in e for k in ("HTTP 429", "HTTP 418", "HTTP 403", "HTTP 5")):
        rec["err"] = e[:200]  # rate limit / ban / server error during this fetch: refetched on the next run
    p = fname(out, m)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with gzip.open(tmp, "wt") as fh:
        json.dump(rec, fh, separators=(",", ":"))
    os.replace(tmp, p)
    return sum(1 for x in c if x is not None), n, len(rec.get("fund", []))


def done_ok(p):
    """True if a bars file exists, holds >= 1 bar and no rate-limit/server error (else it is refetched)."""
    if not os.path.exists(p):
        return False
    try:
        with gzip.open(p, "rt") as fh:
            rec = json.load(fh)
    except Exception:  # noqa: BLE001
        return False
    return not rec.get("err") and any(x is not None for x in rec.get("c") or [])


def cmd_stop(a):
    """Kill other fetch.py processes whose argv holds every --match token (e.g. bars,binance_perp)."""
    want = ["fetch.py"] + [x for x in a.match.split(",") if x]
    me, n = os.getpid(), 0
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        try:
            argv = open(f"/proc/{pid}/cmdline", "rb").read().decode(errors="replace").split("\0")
        except Exception:  # noqa: BLE001
            continue
        if all(any(w in x for x in argv) for w in want) and any("python" in x for x in argv[:1]):
            os.kill(int(pid), 15)
            n += 1
            print("stopped", pid, " ".join(argv).strip(), flush=True)
    print(f"stopped {n}", flush=True)


def cmd_probe(a):
    t1 = int(time.time() // MIN * MIN) - MIN
    t0 = t1 - 3 * 3600
    print("borrowable:", {k: len(v) for k, v in borrowable().items()})
    test = {"bybit_spot": "BTCUSDT", "bybit_perp": "BTCUSDT", "binance_spot": "BTCUSDT", "binance_perp": "BTCUSDT",
            "okx_spot": "BTC-USDT", "okx_perp": "BTC-USDT-SWAP", "gate_spot": "BTC_USDT", "gate_perp": "BTC_USDT",
            "bitget_spot": "BTCUSDT", "bitget_perp": "BTCUSDT", "mexc_spot": "BTCUSDT", "mexc_perp": "BTC_USDT"}
    for n in MARKETS:
        v = n.split("_")[0]
        pace = Pacer(RPS[v])
        mult = 1.0
        if a.only and n not in a.only.split(","):
            continue
        if n in ("okx_perp", "gate_perp", "mexc_perp"):
            mult = next((x["mult"] for x in tapes.REG[n].markets() if x["s"] == test[n]), 1.0)
        m = {"m": n, "s": test[n], "base": "BTC", "mult": mult}
        try:
            b = BARS[v](m, t0, t1, pace)
            ks = sorted(b)
            line = f"{n:13s} bars {len(b):4d}/180"
            if ks:
                line += f" first {time.strftime('%H:%M', time.gmtime(ks[0]))} last {time.strftime('%H:%M', time.gmtime(ks[-1]))} close {b[ks[-1]][0]} usd/min {b[ks[-1]][1]}"
            # history depth check: one call 13 days back
            back = 6 if v == "gate" else 13
            old = BARS[v](m, t1 - back * 86400, t1 - back * 86400 + 3600, pace)
            line += f" | {back}d-ago 1h: {len(old)} bars"
            if n.endswith("perp"):
                fu = FUND[v](m, t1 - 3 * 86400, t1, pace)
                line += f" | funding 3d: {len(fu)} rows, latest {max(fu) if fu else None}"
            bi, ak = book(m, pace)
            if bi and ak:
                mid = (bi[0][0] + ak[0][0]) / 2
                d1 = sum(p * q for p, q in bi if p >= mid * 0.99) + sum(p * q for p, q in ak if p <= mid * 1.01)
                line += f" | book {len(bi)}/{len(ak)} lvls spread {(ak[0][0] / bi[0][0] - 1) * 1e4:.1f}bp depth1% ${d1:,.0f}"
            else:
                line += " | book EMPTY"
            print(line, flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"{n:13s} ERROR {type(e).__name__}: {e}", flush=True)
        if tapes.LAST_ERR.get(n):
            print(f"{'':13s} last http error: {tapes.LAST_ERR[n]}", flush=True)


def cmd_bars(a):
    os.makedirs(a.out, exist_ok=True)
    up = os.path.join(a.out, "universe.json")
    if os.path.exists(up):
        uni = json.load(open(up))
        print(f"universe from {up}: {len(uni['markets'])} markets", flush=True)
    else:
        print("building universe ...", flush=True)
        ms = universe(a.min_qvol, [x for x in a.only.split(",") if x] or None)
        t1 = int(time.time() // 3600 * 3600)
        uni = {"t0": t1 - int(a.days * 86400), "t1": t1, "min_qvol": a.min_qvol, "markets": ms, "borrow": borrowable()}
        json.dump(uni, open(up, "w"))
        print(f"universe: {len(ms)} markets on {len({m['base'] for m in ms})} bases; window "
              f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(uni['t0']))} .. {time.strftime('%Y-%m-%d %H:%M', time.gmtime(uni['t1']))} UTC", flush=True)
        for n in MARKETS:
            print(f"  {n}: {sum(1 for m in ms if m['m'] == n)}", flush=True)
    todo = uni["markets"]
    if a.only and not a.add:
        only = {x for x in a.only.split(",") if x}
        todo = [m for m in todo if m["m"] in only]
        print(f"--only {a.only}: {len(todo)} markets", flush=True)
    if a.wait_log:
        print(f"waiting for 'BOOKS DONE' in {a.wait_log} ...", flush=True)
        while True:
            try:
                if "BOOKS DONE" in open(a.wait_log).read():
                    break
            except OSError:
                pass
            time.sleep(30)
        print(time.strftime("%H:%M:%S"), "books done, starting bars", flush=True)
    if a.add:
        # add markets to an existing universe (e.g. one whose ticker list failed at setup) and fetch only those
        have = {(m["m"], m["s"]) for m in uni["markets"]}
        cnt = {}
        for m in uni["markets"]:
            cnt[m["base"]] = cnt.get(m["base"], 0) + 1
        rows = []
        for n in a.add.split(","):
            mk = tapes.REG[n]
            ms = mk.markets()
            tk = tickers_retry(mk, ms)
            print(f"  add {n}: {len(ms)} markets, {len(tk)} tickers {tapes.LAST_ERR.get(n, '')}", flush=True)
            for m in ms:
                bid, ask, qv = tk.get(m["s"], (None, None, None))
                if m.get("quote") == "USDT" and m.get("base") and (qv or 0) >= uni["min_qvol"] and (n, m["s"]) not in have:
                    rows.append({"m": n, "s": m["s"], "base": m["base"].upper(), "mult": m.get("mult", 1.0), "fee": mk.fee,
                                 "bid": bid, "ask": ask, "qv": qv})
        for r in rows:
            cnt[r["base"]] = cnt.get(r["base"], 0) + 1
        rows = [r for r in rows if cnt[r["base"]] >= 2]
        uni["markets"] += rows
        json.dump(uni, open(up + ".tmp", "w"))
        os.replace(up + ".tmp", up)
        print(f"added {len(rows)} markets ({', '.join(sorted({r['m'] for r in rows}))}); universe now {len(uni['markets'])}", flush=True)
        todo = rows
    t0, t1 = uni["t0"], uni["t1"]
    by_v = {}
    for m in todo:
        by_v.setdefault(m["m"].split("_")[0], []).append(m)
    stats, lock = {}, threading.Lock()

    def run(v, ms):
        pace = Pacer(a.rps or RPS[v])
        for m in sorted(ms, key=lambda x: -(x["qv"] or 0)):
            if done_ok(fname(a.out, m)):
                with lock:
                    stats[v] = stats.get(v, 0) + 1
                continue
            try:
                got, n, nf = fetch_market(m, t0, t1, pace, a.out)
            except Exception as e:  # noqa: BLE001
                print(f"{m['m']} {m['s']} ERROR {type(e).__name__}: {e} | {tapes.LAST_ERR.get(m['m'], '')}", flush=True)
                continue
            with lock:
                stats[v] = stats.get(v, 0) + 1
                k = stats[v]
            if k % 25 == 0 or got == 0:
                print(f"{time.strftime('%H:%M:%S')} {v} {k}/{len(ms)} {m['m']} {m['s']} bars {got}/{n} funding {nf}"
                      + (f" | {tapes.LAST_ERR.get(m['m'], '')}" if got == 0 else ""), flush=True)

    th = [threading.Thread(target=run, args=(v, ms), daemon=True) for v, ms in by_v.items()]
    for t in th:
        t.start()
    for t in th:
        t.join()
    print("ALL DONE " + " ".join(f"{v}={stats.get(v, 0)}/{len(ms)}" for v, ms in by_v.items()), flush=True)


def cmd_books(a):
    uni = json.load(open(os.path.join(a.out, "universe.json")))
    only = {x for x in a.only.split(",") if x}
    by_v = {}
    for m in uni["markets"]:
        if only and m["m"] not in only:
            continue
        by_v.setdefault(m["m"].split("_")[0], []).append(m)
    path, lock = os.path.join(a.out, "books.jsonl.gz"), threading.Lock()
    for rep in range(a.repeat):
        t_start = time.time()
        cnt = {}

        def run(v, ms):
            pace = Pacer(RPS[v])
            for m in ms:
                try:
                    bi, ak = book(m, pace)
                except Exception:  # noqa: BLE001
                    continue
                if not bi or not ak:
                    continue
                mid = (bi[0][0] + ak[0][0]) / 2
                rec = {"m": m["m"], "s": m["s"], "base": m["base"], "ts": int(time.time()),
                       "b": [[p, q] for p, q in bi if p >= mid * 0.97], "a": [[p, q] for p, q in ak if p <= mid * 1.03]}
                with lock:
                    with gzip.open(path, "at") as fh:
                        fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
                    cnt[v] = cnt.get(v, 0) + 1

        th = [threading.Thread(target=run, args=(v, ms), daemon=True) for v, ms in by_v.items()]
        for t in th:
            t.start()
        for t in th:
            t.join()
        print(f"{time.strftime('%H:%M:%S')} snapshot {rep + 1}/{a.repeat}: " + " ".join(f"{v}={cnt.get(v, 0)}/{len(ms)}" for v, ms in by_v.items())
              + f" in {time.time() - t_start:.0f}s", flush=True)
        if rep + 1 < a.repeat:
            time.sleep(max(0.0, a.every - (time.time() - t_start)))
    print("BOOKS DONE", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["probe", "bars", "books", "stop"])
    ap.add_argument("--out", default="/tmp/br")
    ap.add_argument("--days", type=float, default=14)
    ap.add_argument("--min-qvol", type=float, default=200_000, help="skip markets under this 24 h USD volume")
    ap.add_argument("--only", default="", help="comma list of markets (default all ten)")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--every", type=float, default=600)
    ap.add_argument("--add", default="", help="bars: add these markets to the existing universe.json and fetch only them")
    ap.add_argument("--rps", type=float, default=0, help="bars: requests/s per venue (default per-venue RPS table)")
    ap.add_argument("--wait-log", default="", help="bars: wait until this log contains 'BOOKS DONE' before fetching")
    ap.add_argument("--match", default="", help="stop: comma tokens every killed process's argv must contain")
    a = ap.parse_args()
    {"probe": cmd_probe, "bars": cmd_bars, "books": cmd_books, "stop": cmd_stop}[a.cmd](a)


if __name__ == "__main__":
    main()
