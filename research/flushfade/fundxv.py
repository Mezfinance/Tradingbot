"""Funding-settlement drift on every perp venue (12-09, Jerome: "this is Bybit only? run it on Gate, MEXC, OKX etc.").

Each venue sets its own funding rate and schedule, so extreme-funding settlements elsewhere can be extra events,
not the same Bybit move. Same test as fundrift.py on 1m bars: Bybit, Binance, OKX, Bitget, Gate, MEXC, Hyperliquid.
Read only, stdlib, public endpoints; flush.py (beside it) only for cost / summary helpers.

  python fundxv.py probe --dir /tmp/fx                 # per venue: universe size, one coin's funding + one bar window
  python fundxv.py fetch --dir /tmp/fx --days 90       # funding history per coin (24h turnover >= $2M), then 1m bars
                                                      # T-120..T+62 min around every |f| >= --thr settlement (threads
                                                      # per venue, resumable: DIR/xv_<venue>.json)
  python fundxv.py study --dir /tmp/fx > fundxv.txt

Bars: Gate's API keeps only ~10,000 1m candles, older Gate windows come from download.gatedata.org monthly files
(columns timestamp, size, close, high, low, open; the current month isn't published, so early-month gaps stay
empty); Hyperliquid serves only the last 5,000 candles (~3.5 days), so most HL events have no bars (counted).
Price at offset m = open of the 1m bar at T+m (offset 0 = first trade after T: optimistic fill, see fundticks.py).
Cells (per venue, |f| >= 0.5 / 1%): FADE (against the payers' direction) T -> T+1/2/5/15/60 min; RUN (with it) from
T-60/-15 min closed at the T bar open, held through the snapshot so it collects |f|; BOTH = RUN -15 + FADE to +2
(4 x cost). Cost/side = venue taker fee + half spread floor 0.03% (no books) + 0.10 sqrt(size / (24 x hour
turnover)); size = min(cap, 2% of the hour's turnover before T-60). COMBINED: all venues' trades for one cell, an
event = (coin, T): same coin settling at the same minute on several venues counts once (more depth, not more
events); rows for all venues, without Binance, and Jerome's accounts (bybit, gate, mexc, okx, hl). ROBUSTNESS: the main
cells without the top 3 / top 5 coins by $ and the worst leave-one-coin-out.
"""
import argparse
import gzip
import io
import json
import os
import re
import statistics as stt
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
M = 60
UA = {"User-Agent": "Mozilla/5.0 (research)", "Content-Type": "application/json"}
VENUES = ["bybit", "binance", "okx", "bitget", "gate", "mexc", "hl"]
FEES = {"bybit": 0.00055, "binance": 0.0005, "okx": 0.0005, "bitget": 0.0006, "gate": 0.0005, "mexc": 0.0002,
        "hl": 0.00045}
GAPS = {"bybit": 0.15, "binance": 0.15, "okx": 0.25, "bitget": 0.12, "gate": 0.12, "mexc": 0.25, "hl": 0.3}
ACCOUNTS = ["bybit", "gate", "mexc", "okx", "hl", "bitget"]  # Jerome 12-09: tradable perps (no Binance for now)
_last, _lock = {}, threading.Lock()


def http(url, body=None, tries=4, gap=0.15):
    host = urllib.parse.urlparse(url).netloc
    for i in range(tries):
        with _lock:
            t = max(time.time(), _last.get(host, 0) + gap)
            _last[host] = t
        w = t - time.time()
        if w > 0:
            time.sleep(w)
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (418, 429, 403) or e.code >= 500:
                time.sleep(3 + 3 * i)
                continue
            return {"_http": e.code}
        except Exception:
            time.sleep(1 + i)
    return None


def base_of(v, sym):
    b = {"okx": sym.split("-")[0], "gate": sym.split("_")[0], "mexc": sym.split("_")[0], "hl": sym}.get(
        v, sym[:-4] if sym.endswith("USDT") else sym)
    if v == "hl" and b.startswith("k") and b[1:].isupper():
        b = b[1:]
    m = re.match(r"^(1000000|100000|10000|1000)([A-Z0-9]+)$", b)
    return (m.group(2) if m else b).upper()


# ---------------- per-venue adapters: universe() -> [(sym, turnover24)], funding(sym, t0) -> [(t, f)],
# ---------------- bars(sym, a, b) -> [(t, open, usd)] (seconds)
def f_(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


class Bybit:
    B = "https://api.bybit.com/v5/market"

    def universe(self):
        j = http(f"{self.B}/tickers?category=linear", gap=GAPS["bybit"]) or {}
        return [(r["symbol"], f_(r.get("turnover24h"))) for r in (j.get("result") or {}).get("list") or []
                if r["symbol"].endswith("USDT")]

    def funding(self, s, t0):
        out, end = {}, int(time.time() * 1000)
        for _ in range(40):
            j = http(f"{self.B}/funding/history?category=linear&symbol={s}&startTime={t0 * 1000}&endTime={end}&limit=200",
                     gap=GAPS["bybit"]) or {}
            lst = (j.get("result") or {}).get("list") or []
            for x in lst:
                out[int(x["fundingRateTimestamp"]) // 1000] = f_(x["fundingRate"])
            if len(lst) < 200:
                break
            end = min(int(x["fundingRateTimestamp"]) for x in lst) - 1
        return sorted(out.items())

    def bars(self, s, a, b):
        j = http(f"{self.B}/kline?category=linear&symbol={s}&interval=1&start={a * 1000}&end={b * 1000}&limit=200",
                 gap=GAPS["bybit"]) or {}
        return [(int(r[0]) // 1000, f_(r[1]), f_(r[6])) for r in (j.get("result") or {}).get("list") or []]


class Binance:
    B = "https://fapi.binance.com/fapi/v1"

    def universe(self):
        j = http(f"{self.B}/ticker/24hr", gap=0.5) or []
        return [(r["symbol"], f_(r.get("quoteVolume"))) for r in j if isinstance(r, dict) and r.get("symbol", "").endswith("USDT")]

    def funding(self, s, t0):
        out, st = {}, t0 * 1000
        for _ in range(20):
            j = http(f"{self.B}/fundingRate?symbol={s}&startTime={st}&limit=1000", gap=GAPS["binance"])
            if not isinstance(j, list) or not j:
                break
            for x in j:
                out[int(x["fundingTime"]) // 1000] = f_(x["fundingRate"])
            if len(j) < 1000:
                break
            st = int(j[-1]["fundingTime"]) + 1
        return sorted(out.items())

    def bars(self, s, a, b):
        j = http(f"{self.B}/klines?symbol={s}&interval=1m&startTime={a * 1000}&endTime={b * 1000}&limit=200",
                 gap=GAPS["binance"])
        return [(int(r[0]) // 1000, f_(r[1]), f_(r[7])) for r in j] if isinstance(j, list) else []


class Okx:
    B = "https://www.okx.com/api/v5"

    def universe(self):
        j = http(f"{self.B}/market/tickers?instType=SWAP", gap=GAPS["okx"]) or {}
        return [(r["instId"], f_(r.get("volCcy24h")) * f_(r.get("last"))) for r in j.get("data") or []
                if r["instId"].endswith("-USDT-SWAP")]

    def funding(self, s, t0):
        out, after = {}, ""
        for _ in range(30):
            j = http(f"{self.B}/public/funding-rate-history?instId={s}&limit=100" + (f"&after={after}" if after else ""),
                     gap=GAPS["okx"]) or {}
            d = j.get("data") or []
            for x in d:
                out[int(x["fundingTime"]) // 1000] = f_(x.get("realizedRate") or x.get("fundingRate"))
            if len(d) < 100 or min(int(x["fundingTime"]) for x in d) // 1000 < t0:
                break
            after = min(int(x["fundingTime"]) for x in d)
        return sorted((t, f) for t, f in out.items() if t >= t0)

    def bars(self, s, a, b):
        out, after = {}, (b + M) * 1000
        for _ in range(4):
            j = http(f"{self.B}/market/history-candles?instId={s}&bar=1m&after={after}&limit=100", gap=GAPS["okx"]) or {}
            d = j.get("data") or []
            for r in d:
                out[int(r[0]) // 1000] = (f_(r[1]), f_(r[7]))
            if not d or int(d[-1][0]) // 1000 <= a:
                break
            after = int(d[-1][0])
        return [(t, o, u) for t, (o, u) in sorted(out.items()) if a <= t <= b]


class Bitget:
    B = "https://api.bitget.com/api/v2/mix/market"

    def universe(self):
        j = http(f"{self.B}/tickers?productType=USDT-FUTURES", gap=GAPS["bitget"]) or {}
        return [(r["symbol"], f_(r.get("usdtVolume") or r.get("quoteVolume"))) for r in j.get("data") or []]

    def funding(self, s, t0):
        out = {}
        for pg in range(1, 30):
            j = http(f"{self.B}/history-fund-rate?symbol={s}&productType=USDT-FUTURES&pageSize=100&pageNo={pg}",
                     gap=GAPS["bitget"]) or {}
            d = j.get("data") or []
            for x in d:
                out[int(x["fundingTime"]) // 1000] = f_(x["fundingRate"])
            if len(d) < 100 or min(int(x["fundingTime"]) for x in d) // 1000 < t0:
                break
        return sorted((t, f) for t, f in out.items() if t >= t0)

    def bars(self, s, a, b):
        j = http(f"{self.B}/history-candles?symbol={s}&productType=USDT-FUTURES&granularity=1m&startTime={a * 1000}"
                 f"&endTime={(b + M) * 1000}&limit=200", gap=GAPS["bitget"]) or {}
        return sorted((int(r[0]) // 1000, f_(r[1]), f_(r[6])) for r in j.get("data") or [] if a <= int(r[0]) // 1000 <= b)


class Gate:
    B = "https://api.gateio.ws/api/v4/futures/usdt"
    ARCH = "https://download.gatedata.org/futures_usdt/candlesticks_1m/{ym}/{c}-{ym}.csv.gz"

    def __init__(self):
        self.qm, self.arch = {}, {}

    def universe(self):
        for r in http(f"{self.B}/contracts", gap=GAPS["gate"]) or []:
            if isinstance(r, dict):
                self.qm[r["name"]] = f_(r.get("quanto_multiplier")) or 1.0
        j = http(f"{self.B}/tickers", gap=GAPS["gate"]) or []
        return [(r["contract"], f_(r.get("volume_24h_quote") or r.get("volume_24h_settle"))) for r in j if isinstance(r, dict)]

    def funding(self, s, t0):
        out, to = {}, int(time.time())
        for _ in range(10):
            j = http(f"{self.B}/funding_rate?contract={s}&limit=1000&from={t0}&to={to}", gap=GAPS["gate"])
            if not isinstance(j, list) or not j:
                break
            for x in j:
                out[int(x["t"])] = f_(x["r"])
            if len(j) < 1000:
                break
            to = min(int(x["t"]) for x in j) - 1
        return sorted((t, f) for t, f in out.items() if t >= t0)

    def bars(self, s, a, b):
        if time.time() - a < 6.5 * 86400:
            j = http(f"{self.B}/candlesticks?contract={s}&interval=1m&from={a}&to={b}", gap=GAPS["gate"])
            if isinstance(j, list) and j:
                return [(int(r["t"]), f_(r["o"]), f_(r.get("sum"))) for r in j]
        out = []
        for t in (a, b):
            g = time.gmtime(t)
            ym = f"{g.tm_year}{g.tm_mon:02d}"
            k = (s, ym)
            if k not in self.arch:
                self.arch[k] = {}
                try:
                    req = urllib.request.Request(self.ARCH.format(ym=ym, c=s), headers=UA)
                    raw = urllib.request.urlopen(req, timeout=60).read()
                    txt = gzip.GzipFile(fileobj=io.BytesIO(raw)).read().decode("utf-8", "replace")
                    qm = self.qm.get(s, 1.0)
                    for ln in txt.splitlines():
                        p = ln.split(",")
                        if len(p) >= 6 and p[0][:1].isdigit():
                            ts = int(float(p[0]))
                            ts = ts // 1000 if ts > 1e11 else ts
                            self.arch[k][ts] = (f_(p[5]), f_(p[1]) * qm * f_(p[2]))
                except Exception:
                    pass
                if len(self.arch) > 40:  # keep memory small
                    self.arch.pop(next(iter(self.arch)))
                    self.arch[k] = self.arch.get(k, {})
        seen = {}
        for k2, d in self.arch.items():
            if k2[0] == s:
                for ts in range(a - a % M, b + 1, M):
                    if ts in d:
                        seen[ts] = d[ts]
        out = [(t, o, u) for t, (o, u) in sorted(seen.items())]
        return out


class Mexc:
    B = "https://contract.mexc.com/api/v1/contract"

    def universe(self):
        j = http(f"{self.B}/ticker", gap=GAPS["mexc"]) or {}
        return [(r["symbol"], f_(r.get("amount24"))) for r in j.get("data") or [] if r.get("symbol", "").endswith("_USDT")]

    def funding(self, s, t0):
        out = {}
        for pg in range(1, 30):
            j = http(f"{self.B}/funding_rate/history?symbol={s}&page_num={pg}&page_size=100", gap=GAPS["mexc"]) or {}
            d = (j.get("data") or {}).get("resultList") or []
            for x in d:
                out[int(x["settleTime"]) // 1000] = f_(x["fundingRate"])
            if len(d) < 100 or min(int(x["settleTime"]) for x in d) // 1000 < t0:
                break
        return sorted((t, f) for t, f in out.items() if t >= t0)

    def bars(self, s, a, b):
        j = http(f"{self.B}/kline/{s}?interval=Min1&start={a}&end={b}", gap=GAPS["mexc"]) or {}
        d = j.get("data") or {}
        ts, op, am = d.get("time") or [], d.get("open") or [], d.get("amount") or []
        return [(int(t), f_(o), f_(u)) for t, o, u in zip(ts, op, am)]


class Hl:
    B = "https://api.hyperliquid.xyz/info"

    def universe(self):
        j = http(self.B, {"type": "metaAndAssetCtxs"}, gap=GAPS["hl"])
        if not isinstance(j, list) or len(j) < 2:
            return []
        return [(u["name"], f_(c.get("dayNtlVlm"))) for u, c in zip(j[0]["universe"], j[1])]

    def funding(self, s, t0):
        out, st = {}, t0 * 1000
        for _ in range(10):
            j = http(self.B, {"type": "fundingHistory", "coin": s, "startTime": st}, gap=GAPS["hl"])
            if not isinstance(j, list) or not j:
                break
            for x in j:
                out[int(x["time"]) // 1000 // M * M] = f_(x["fundingRate"])
            if len(j) < 500:
                break
            st = int(j[-1]["time"]) + 1
        return sorted(out.items())

    def bars(self, s, a, b):
        j = http(self.B, {"type": "candleSnapshot", "req": {"coin": s, "interval": "1m", "startTime": a * 1000,
                                                             "endTime": b * 1000}}, gap=GAPS["hl"])
        return [(int(r["t"]) // 1000, f_(r["o"]), f_(r["v"]) * f_(r["o"])) for r in j] if isinstance(j, list) else []


ADAPT = {"bybit": Bybit, "binance": Binance, "okx": Okx, "bitget": Bitget, "gate": Gate, "mexc": Mexc, "hl": Hl}


def cmd_probe(a):
    t0 = int(time.time() - 10 * 86400)
    for v in a.venues.split(","):
        A = ADAPT[v]()
        try:
            u = sorted(A.universe(), key=lambda r: -r[1])
            big = [r for r in u if r[1] >= a.min_turn]
            sym = big[min(5, len(big) - 1)][0] if big else None
            fu = A.funding(sym, t0) if sym else []
            iv = sorted({fu[i + 1][0] - fu[i][0] for i in range(len(fu) - 1)})[:3] if len(fu) > 1 else []
            T = fu[-3][0] if len(fu) >= 3 else int(time.time()) // 3600 * 3600
            bs = A.bars(sym, T - 120 * M, T + 62 * M) if sym else []
            old = A.bars(sym, T - 9 * 86400 - 120 * M, T - 9 * 86400) if sym else []
            print(f"{v:<8} universe {len(u)} (>= ${a.min_turn / 1e6:.0f}M: {len(big)}), {sym}: funding {len(fu)} in 10 d "
                  f"(intervals {[x // M for x in iv]} min, last {fu[-1] if fu else None}), bars around T {len(bs)}/183 "
                  f"(first {bs[0] if bs else None}), 9 d ago {len(old)}/121", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"{v:<8} ERROR {repr(e)[:200]}", flush=True)
    print("probe done")
    return 0


def fetch_venue(v, a):
    path = os.path.join(a.dir, f"xv_{v}.json")
    st = json.load(open(path)) if os.path.exists(path) else {"funding": {}, "turn": {}, "bars": {}}
    A = ADAPT[v]()
    t0 = int(time.time() - a.days * 86400)
    u = [r for r in A.universe() if r[1] >= a.min_turn]
    st["turn"].update({s: t for s, t in u})

    def save():
        json.dump(st, open(path + ".tmp", "w"))
        os.replace(path + ".tmp", path)

    for i, (s, _) in enumerate(u, 1):
        if s not in st["funding"]:
            st["funding"][s] = A.funding(s, t0)
        if i % 25 == 0 or i == len(u):
            save()
            print(f"  {v} funding {i}/{len(u)}", flush=True)
    evs = [(s, t) for s, rows in st["funding"].items() for t, f in rows if abs(f) * 100 >= a.thr]
    todo = [(s, t) for s, t in evs if f"{s}|{t}" not in st["bars"]]
    print(f"  {v}: {len(evs)} settlements |f| >= {a.thr}%, {len(todo)} bar windows to fetch", flush=True)
    for i, (s, t) in enumerate(sorted(todo, key=lambda x: x[1]), 1):
        st["bars"][f"{s}|{t}"] = A.bars(s, t - 120 * M, t + 62 * M)
        if i % 25 == 0 or i == len(todo):
            save()
            print(f"  {v} bars {i}/{len(todo)}", flush=True)
    save()
    got = sum(1 for k, b in st["bars"].items() if len(b) >= 100)
    print(f"{v} done: {len(u)} coins, {len(evs)} events, {got} with bars", flush=True)


def cmd_fetch(a):
    os.makedirs(a.dir, exist_ok=True)
    th = []
    for v in a.venues.split(","):
        def run(v=v):
            try:
                fetch_venue(v, a)
            except Exception as e:  # noqa: BLE001
                print(f"{v} FAILED {repr(e)[:200]}", flush=True)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        th.append(t)
    for t in th:
        t.join()
    print("fetch done", flush=True)
    return 0


def load(a):
    evs, cov = [], {}
    for v in a.venues.split(","):
        path = os.path.join(a.dir, f"xv_{v}.json")
        if not os.path.exists(path):
            continue
        st = json.load(open(path))
        n_ev = n_b = 0
        for s, rows in st["funding"].items():
            for t, f in rows:
                if abs(f) * 100 < a.thr:
                    continue
                n_ev += 1
                bs = st["bars"].get(f"{s}|{t}") or []
                op = {int(x[0]): x[1] for x in bs}
                tv = {int(x[0]): x[2] for x in bs}
                if op.get(t) is None or op.get(t - 60 * M) is None:
                    continue
                n_b += 1
                turn60 = sum(tv.get(t - 120 * M + k * M, 0.0) for k in range(60))
                evs.append({"v": v, "sym": s, "base": base_of(v, s), "T": t, "f": f, "p": op, "turn60": turn60})
        cov[v] = (n_ev, n_b)
    evs.sort(key=lambda e: e["T"])
    return evs, cov


def px(e, m):
    return e["p"].get(e["T"] + m * M)


def trade(e, kind, a, ca, flush):
    d = -1 if e["f"] > 0 else 1
    size = min(a.cap, a.turn_cap * e["turn60"]) if e["turn60"] > 0 else 0
    if size < 100:
        return None
    ca.fee = FEES[e["v"]]
    c = flush.cost_side(size, e["turn60"], None, ca)
    if kind[0] == "FADE":
        p0, p1 = px(e, 0), px(e, kind[1])
        if not p0 or not p1:
            return None
        net = -d * (p1 / p0 - 1) - 2 * c
        t_in, t_out = e["T"], e["T"] + kind[1] * M
    elif kind[0] == "RUN":
        p0, p1 = px(e, -kind[1]), px(e, 0)
        if not p0 or not p1:
            return None
        net = d * (p1 / p0 - 1) - d * e["f"] - 2 * c
        t_in, t_out = e["T"] - kind[1] * M, e["T"]
    else:  # BOTH: RUN -15 then FADE to +2
        pa, p0, pb = px(e, -15), px(e, 0), px(e, 2)
        if not pa or not p0 or not pb:
            return None
        net = d * (p0 / pa - 1) - d * e["f"] - 2 * c - d * (pb / p0 - 1) - 2 * c
        t_in, t_out = e["T"] - 15 * M, e["T"] + 2 * M
    return {"t": t_in, "t_out": t_out, "net": net, "usd": net * size, "sym": e["sym"], "base": e["base"], "v": e["v"],
            "T": e["T"], "f": e["f"]}


KINDS = [("FADE", 1), ("FADE", 2), ("FADE", 5), ("FADE", 15), ("FADE", 60), ("RUN", 60), ("RUN", 15), ("BOTH", 0)]


def lab(k):
    return {"FADE": f"FADE T->+{k[1]}m", "RUN": f"RUN -{k[1]}m->T +fund", "BOTH": "BOTH -15m->T->+2m"}[k[0]]


def robust_line(head, rs, days, mid, flush):
    by = {}
    for r in rs:
        by.setdefault(r["base"], []).append(r)
    order = sorted(by, key=lambda b: -sum(r["usd"] for r in by[b]))
    s = flush.summary(rs, days)
    out = [f"{head} all ${s['usd_d']:5.0f}/d {s['mean']*100:+.2f}%"]
    for n in (3, 5):
        ex = [r for r in rs if r["base"] not in order[:n]]
        se = flush.summary(ex, days)
        if not se:
            continue
        h1 = flush.summary([r for r in ex if r["t"] < mid], days / 2)
        h2 = flush.summary([r for r in ex if r["t"] >= mid], days / 2)
        hs = "/".join(f"{h['mean']*100:+.2f}" if h else "n/a" for h in (h1, h2))
        out.append(f"ex-top{n} ${se['usd_d']:5.0f}/d {se['mean']*100:+.2f}% win {se['win']*100:.0f}% "
                   f"[{se['lo']*100:+.2f},{se['hi']*100:+.2f}] H {hs}")
    if len(by) > 1:
        loo = min((flush.summary([r for r in rs if r["base"] != b], days)["mean"], b) for b in order)
        out.append(f"LOO worst {loo[0]*100:+.2f}% (no {loo[1]})")
    out.append("top3 " + ",".join(order[:3]))
    return " | ".join(out)


def cmd_study(a):
    sys.path.insert(0, a.dir)
    import flush
    ca = SimpleNamespace(fee=0.0, min_half_spread=a.min_half_spread, book_mult=1.0, turn_cap=a.turn_cap)
    evs, cov = load(a)
    if not evs:
        print("no events with bars (run fetch first?)")
        return 1
    t0, t1 = evs[0]["T"], evs[-1]["T"]
    days = max((t1 - t0) / 86400, 1)
    mid = t0 + (t1 - t0) / 2
    print(f"FUNDING DRIFT ACROSS VENUES: {len(evs)} settlements |f| >= {a.thr}% with bars, "
          f"{time.strftime('%Y-%m-%d', time.gmtime(t0))} .. {time.strftime('%Y-%m-%d', time.gmtime(t1))} ({days:.0f} d); "
          f"cap ${a.cap:,.0f}, entry/exit = 1m bar opens (T bar open = first trade after T, optimistic)")
    print("coverage (events |f| >= thr / with bars): " + ", ".join(f"{v} {n}/{b}" for v, (n, b) in cov.items()))

    def hh(h):
        return f"{h['mean'] * 100:+6.2f}%" if h else "   n/a "

    print("\n=== PER VENUE ===")
    for v in VENUES:
        sub = [e for e in evs if e["v"] == v]
        if not sub:
            continue
        for th in a.groups:
            s2 = [e for e in sub if abs(e["f"]) * 100 >= th]
            if len(s2) < 5:
                continue
            print(f"  {v} |f| >= {th:g}%: {len(s2)} events ({len(s2) / days:.1f}/d), f>0 {sum(1 for e in s2 if e['f'] > 0)}, "
                  f"{len({e['sym'] for e in s2})} coins")
            for k in KINDS:
                rs = [r for r in (trade(e, k, a, ca, flush) for e in s2) if r]
                if len(rs) < 5:
                    continue
                s = flush.summary(rs, days)
                h1 = flush.summary([r for r in rs if r["t"] < mid], days / 2)
                h2 = flush.summary([r for r in rs if r["t"] >= mid], days / 2)
                print(f"    {lab(k):<20} {flush.fmt(s)} H1 {hh(h1)} H2 {hh(h2)} ${s['usd_d']:6.0f}/d")
        print()

    print("=== COMBINED (an event = coin + settlement minute; several venues at the same minute = one event) ===")
    sets = [("all venues", VENUES), ("without binance", [v for v in VENUES if v != "binance"]), ("your accounts", ACCOUNTS)]
    for th in a.groups:
        for k in KINDS:
            for name, vs in sets:
                rs = [r for r in (trade(e, k, a, ca, flush) for e in evs if e["v"] in vs and abs(e["f"]) * 100 >= th) if r]
                if len(rs) < 5:
                    continue
                uniq = {(r["base"], r["T"]) for r in rs}
                multi = sum(1 for u in uniq if sum(1 for r in rs if (r["base"], r["T"]) == u) > 1)
                s = flush.summary(rs, days)
                h1 = flush.summary([r for r in rs if r["t"] < mid], days / 2)
                h2 = flush.summary([r for r in rs if r["t"] >= mid], days / 2)
                print(f"  |f|>={th:<3g} {lab(k):<20} {name:<16} events {len(uniq) / days:5.1f}/d ({multi} on 2+ venues) "
                      f"trades {flush.fmt(s)} H1 {hh(h1)} H2 {hh(h2)} ${s['usd_d']:6.0f}/d")
            print()

    print("=== ROBUSTNESS: without the top coins by $ (coin = base, all its venues) and leave-one-coin-out ===")
    for th in a.groups:
        for k in [("FADE", 1), ("FADE", 2), ("FADE", 60), ("BOTH", 0)]:
            for name, vs in (("your accounts", ACCOUNTS), ("all venues", VENUES)):
                rs = [r for r in (trade(e, k, a, ca, flush) for e in evs if e["v"] in vs and abs(e["f"]) * 100 >= th) if r]
                if len(rs) < 10:
                    continue
                print("  " + robust_line(f"|f|>={th:<3g} {lab(k):<20} {name:<14}", rs, days, mid, flush))
        print()

    print("=== TOP COINS, |f| >= 1% FADE T->+2m, all venues ===")
    rs = [r for r in (trade(e, ("FADE", 2), a, ca, flush) for e in evs if abs(e["f"]) * 100 >= 1) if r]
    by = {}
    for r in rs:
        by.setdefault(r["base"], []).append(r)
    for b, v in sorted(by.items(), key=lambda kv: -abs(sum(r["usd"] for r in kv[1])))[:12]:
        print(f"  {b:<10} {len(v):3d}x ${sum(r['usd'] for r in v):+8,.0f} venues {sorted({r['v'] for r in v})}")
    print("  worst 8: " + "; ".join(f"{time.strftime('%m-%d %H:%M', time.gmtime(r['T']))} {r['v']} {r['sym']} "
                                   f"f {r['f'] * 100:+.2f}% {r['net'] * 100:+.1f}%" for r in sorted(rs, key=lambda r: r['net'])[:8]))
    return 0


def legs_both(e, size, c):
    """BOTH split into its two legs, each with its worst adverse move on 1m OPENS (no highs/lows stored, so real
    wicks are worse: see --wick). RUN = side d from T-15 to the T open, collects |f|; FADE = side -d from T to +2."""
    d = -1 if e["f"] > 0 else 1
    out = []
    for side, a0, a1, fund in ((d, -15, 0, -d * e["f"]), (-d, 0, 2, 0.0)):
        p0, p1 = px(e, a0), px(e, a1)
        if not p0 or not p1:
            return None
        path = [px(e, m) for m in range(a0, a1 + 1)]
        mae = max(max(0.0, -side * (p / p0 - 1)) for p in path if p)
        out.append({"ret": side * (p1 / p0 - 1) + fund - 2 * c, "mae": mae})
    return out


def lev_trades(evs, vs, th, notional, a, ca, flush, one_venue):
    rs = []
    for e in evs:
        if e["v"] not in vs or abs(e["f"]) * 100 < th:
            continue
        size = min(notional, a.turn_cap * e["turn60"]) if e["turn60"] > 0 else 0
        if size < 100:
            continue
        ca.fee = FEES[e["v"]]
        c = flush.cost_side(size, e["turn60"], None, ca)
        lg = legs_both(e, size, c)
        if lg:
            rs.append({"t": e["T"] - 15 * M, "t_out": e["T"] + 2 * M, "T": e["T"], "v": e["v"], "base": e["base"],
                       "sym": e["sym"], "f": e["f"], "size": size, "turn60": e["turn60"], "legs": lg})
    if one_venue:  # one venue per (coin, T): the deepest (most turnover before T-60)
        best = {}
        for r in rs:
            k = (r["base"], r["T"])
            if k not in best or r["turn60"] > best[k]["turn60"]:
                best[k] = r
        rs = sorted(best.values(), key=lambda r: r["t"])
    return rs


def leg_net(lg, L, mmr, wick):
    """Isolated margin at L x: liquidated when the adverse move (x wick stress) reaches 1/L - mmr; then the whole
    margin (1/L of notional) is lost and the leg collects no funding."""
    liq = L > 1 and lg["mae"] * wick >= 1.0 / L - mmr
    return (-1.0 / L if liq else lg["ret"]), liq


def cmd_lev(a):
    sys.path.insert(0, a.dir)
    import flush
    ca = SimpleNamespace(fee=0.0, min_half_spread=a.min_half_spread, book_mult=1.0, turn_cap=a.turn_cap)
    evs, cov = load(a)
    if not evs:
        print("no events with bars (run fetch first?)")
        return 1
    t0, t1 = evs[0]["T"], evs[-1]["T"]
    days = max((t1 - t0) / 86400, 1)
    vs = [v for v in a.accounts.split(",") if v]
    print(f"FUNDING DRIFT LEVERAGE (BOTH -15m->T->+2m, isolated margin): venues {','.join(vs)}; {days:.0f} d; "
          f"size = min(notional, {a.turn_cap * 100:g}% of hour turnover); liquidation at adverse move >= 1/L - "
          f"{a.mmr * 100:g}% on 1m OPENS (wick stress x{a.wick:g} rows multiply the adverse move); a liquidated leg "
          f"loses its whole margin (1/L of notional) and no funding. Fixed budget, no compounding.")
    for th in a.groups:
        for one in (False, True):
            for N in a.notionals:
                rs = lev_trades(evs, vs, th, N, a, ca, flush, one)
                if len(rs) < 5:
                    continue
                tag = "one venue per coin" if one else "every venue"
                print(f"\n=== |f| >= {th:g}%  {tag}  notional ${N:,.0f}/trade: {len(rs)} trades "
                      f"({len(rs) / days:.1f}/d), median size ${sorted(r['size'] for r in rs)[len(rs) // 2]:,.0f} ===")
                # concurrency (unlimited budget): notional open at each trade start, per venue and total
                tot, perv = [], {}
                opens = sorted(rs, key=lambda r: r["t"])
                for r in opens:
                    live = [x for x in opens if x["t"] <= r["t"] < x["t_out"]]
                    tot.append(sum(x["size"] for x in live))
                    pv = sum(x["size"] for x in live if x["v"] == r["v"])
                    perv.setdefault(r["v"], []).append(pv)
                q = lambda xs, f: sorted(xs)[min(len(xs) - 1, int(f * len(xs)))]
                print(f"  concurrent notional: total peak ${max(tot):,.0f} p95 ${q(tot, .95):,.0f} | margin needed at "
                      + " ".join(f"{L:g}x ${max(tot) / L:,.0f} (p95 ${q(tot, .95) / L:,.0f})" for L in a.levs))
                print("  per venue peak/p95: " + "; ".join(f"{v} ${max(x):,.0f}/${q(x, .95):,.0f}"
                                                          for v, x in sorted(perv.items())))
                # liquidation counts
                for wick in sorted({1.0, a.wick}):
                    parts = []
                    for L in a.levs:
                        nl = sum(1 for r in rs for lg in r["legs"] if leg_net(lg, L, a.mmr, wick)[1])
                        usd = sum(r["size"] * sum(leg_net(lg, L, a.mmr, wick)[0] for lg in r["legs"]) for r in rs)
                        parts.append(f"{L:g}x liq legs {nl} -> ${usd / days:,.0f}/d")
                    print(f"  unlimited budget, wick x{wick:g}: " + " | ".join(parts))
                worst = sorted(rs, key=lambda r: -max(lg["mae"] for lg in r["legs"]))[:5]
                print("  worst adverse (opens): " + "; ".join(
                    f"{time.strftime('%m-%d %H:%M', time.gmtime(r['T']))} {r['v']} {r['sym']} f {r['f'] * 100:+.2f}% "
                    f"run {r['legs'][0]['mae'] * 100:.1f}% fade {r['legs'][1]['mae'] * 100:.1f}%" for r in worst))
                # fixed margin budget: skip a trade when its margin doesn't fit (same start: biggest |f| first)
                for B in a.budgets:
                    for L in a.levs:
                        for wick in sorted({1.0, a.wick}):
                            used, pnl, curve, taken, skipped, nliq = [], 0.0, [], 0, 0, 0
                            evq = sorted(rs, key=lambda r: (r["t"], -abs(r["f"])))
                            for r in evq:
                                used = [x for x in used if x[0] > r["t"]]
                                need = r["size"] / L
                                if sum(x[1] for x in used) + need > B:
                                    skipped += 1
                                    continue
                                used.append((r["t_out"], need))
                                net = 0.0
                                for lg in r["legs"]:
                                    n, lq = leg_net(lg, L, a.mmr, wick)
                                    net += n
                                    nliq += lq
                                taken += 1
                                curve.append((r["t_out"], r["size"] * net))
                            eq, peak, dd = 0.0, 0.0, 0.0
                            for _, u in sorted(curve):
                                eq += u
                                peak = max(peak, eq)
                                dd = min(dd, eq - peak)
                            pnl = eq
                            print(f"  budget ${B:,.0f} {L:g}x wick x{wick:g}: taken {taken} skipped {skipped} liq legs "
                                  f"{nliq} | ${pnl / days:,.0f}/d ({pnl / days / B * 100:.2f}%/d of budget) max DD "
                                  f"${dd:,.0f} ({dd / B * 100:.0f}% of budget)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    for name in ("probe", "fetch", "study", "lev"):
        p = sp.add_parser(name)
        p.add_argument("--dir", default="/tmp/fx")
        p.add_argument("--venues", default=",".join(VENUES))
        p.add_argument("--min-turn", type=float, default=2e6)
        p.add_argument("--thr", type=float, default=0.5)
        if name == "fetch":
            p.add_argument("--days", type=float, default=90)
        if name == "lev":
            p.add_argument("--accounts", default=",".join(ACCOUNTS))
            p.add_argument("--notionals", type=lambda s: [float(x) for x in s.split(",")], default=[2000, 10000])
            p.add_argument("--budgets", type=lambda s: [float(x) for x in s.split(",")], default=[6000, 10000])
            p.add_argument("--levs", type=lambda s: [float(x) for x in s.split(",")], default=[1, 3, 5])
            p.add_argument("--mmr", type=float, default=0.005)
            p.add_argument("--wick", type=float, default=1.5)
        if name in ("study", "lev"):
            p.add_argument("--groups", type=lambda s: [float(x) for x in s.split(",")], default=[0.5, 1.0])
            p.add_argument("--cap", type=float, default=10000)
            p.add_argument("--min-half-spread", type=float, default=0.0003)
            p.add_argument("--turn-cap", type=float, default=0.02)
    a = ap.parse_args(argv)
    return {"probe": cmd_probe, "fetch": cmd_fetch, "study": cmd_study, "lev": cmd_lev}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
