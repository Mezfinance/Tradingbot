"""Does perp funding at entry predict squeezes in the shortbook's listing shorts? (Jerome 12-12, after PREDICT.)

Read-only research. Stdlib only, Python 3.9+ (runs on the Mac). Never touches the live book.

  fetch  [--out DIR]       backtest trades (data/s1_trades.json.gz, the 239 Bybit/Gate-shortable core trades) ->
                           funding prints around entry on Bybit / Binance / Gate + Bybit premium index (5m) before
                           entry. One line per trade appended to DIR/fund.jsonl (fsync); a rerun skips done trades.
  paper  [--db A,B] [--out F]  paper (+ live) trades from the shortbook dbs: predicted funding the book recorded at
                           entry (data.perps[venue].funding_rate), first settled print, P&L. Read-only db open.
  bars   [--out DIR]       1 h perp closes from entry-7 d to entry (bybit, gate, binance) -> DIR/bars.jsonl
                           (resumable) for the pre-move test (Jerome: PREDICT faded INTO the listing, then pumped).
  report [--out DIR]       buckets by funding at entry, halves, worst trades, skip rules vs the base book.
                           Writes DIR/report.txt (and prints it).

Signals (all per 8 h, positive = longs pay shorts):
  pre   last settled print at or before entry on the trade's venue (causal; needs the perp to exist before entry)
  first first settled print after entry (within 9 h): what you see on the venue in the first hours
  pred  Bybit predicted rate at entry from the premium index: P = mean 5m premium over the hour before entry,
        rate = P + clamp(0.01% - P, -0.05%, +0.05%) (Bybit's formula at the 8 h default)
  d1    mean print over the first 24 h after entry (LOOK-AHEAD, explanation only, never a rule)
Venue order for the combined signal: bybit, gate, binance (live trades Bybit first, Gate fallback).
Note: 0.01%/8h is the default rate when the perp trades at its index, so 'positive' is normal; the buckets split
below 0, 0..0.01% (baseline) and above.
"""
import argparse, gzip, io, json, math, os, random, sqlite3, statistics, sys, time, urllib.parse, urllib.request, zipfile, csv

HERE = os.path.dirname(os.path.abspath(__file__))
TRADES = os.path.join(HERE, "data", "s1_trades.json.gz")
PREFIXES = ["", "1000", "10000", "1000000", "100000"]
UA = {"User-Agent": "research-script/1.0"}


def http_json(url, params, tries=3):
    q = url + "?" + urllib.parse.urlencode(params)
    err = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(q, headers=UA), timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            err = f"HTTP {e.code}"
            if 400 <= e.code < 500 and e.code not in (418, 429):
                break  # client error (bad symbol, geo block): retrying won't help
        except Exception as e:  # network, timeout, bad json
            err = type(e).__name__
        time.sleep(1.5 * (i + 1))
    raise RuntimeError(err)


def load_trades():
    T = json.load(gzip.open(TRADES))
    out = []
    for t in T:
        if not set(t["venues"]) & {"bybit", "gate"}:
            continue
        kind, exch, base, lts = t["key"].split(":")
        t["base"] = base
        out.append(t)
    return sorted(out, key=lambda t: t["ts"])


# ---------------------------------------------------------------- fetchers: return list of (ts, rate) or raise
def bybit_funding(sym, a, b):
    d = http_json("https://api.bybit.com/v5/market/funding/history",
                  {"category": "linear", "symbol": sym, "startTime": int(a * 1000), "endTime": int(b * 1000), "limit": 200})
    if d.get("retCode") != 0:
        raise RuntimeError(f"bybit {d.get('retCode')} {d.get('retMsg', '')[:60]}")
    return sorted((int(x["fundingRateTimestamp"]) / 1000, float(x["fundingRate"])) for x in d["result"]["list"])


def bybit_premium(sym, a, b):
    d = http_json("https://api.bybit.com/v5/market/premium-index-price-kline",
                  {"category": "linear", "symbol": sym, "interval": "5", "start": int(a * 1000), "end": int(b * 1000), "limit": 1000})
    if d.get("retCode") != 0:
        raise RuntimeError(f"bybit {d.get('retCode')}")
    return sorted((int(x[0]) / 1000, float(x[4])) for x in d["result"]["list"])


FAPI = {"ok": True, "why": ""}  # fapi.binance.com off for the rest of the run after a non-symbol failure (geo block / timeout)
ARCH = {}  # (sym, month) -> rows, so a symbol's month zip is downloaded once


def fapi_get(path, params):
    if not FAPI["ok"]:
        raise RuntimeError("fapi off: " + FAPI["why"])
    try:
        return http_json("https://fapi.binance.com" + path, params, tries=2)
    except RuntimeError as e:
        if str(e) != "HTTP 400":  # 400 = unknown symbol; anything else = fapi unusable from here
            FAPI["ok"] = False; FAPI["why"] = str(e)
            print(f"  binance fapi off for this run ({e}); using the data.binance.vision archive", flush=True)
        raise


def binance_month(sym, ym):
    if (sym, ym) not in ARCH:
        rows = []
        url = f"https://data.binance.vision/data/futures/um/monthly/fundingRate/{sym}/{sym}-fundingRate-{ym}.zip"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                z = zipfile.ZipFile(io.BytesIO(r.read()))
            for row in csv.reader(io.TextIOWrapper(z.open(z.namelist()[0]))):
                if row and row[0].isdigit():
                    rows.append((int(row[0]) / 1000, float(row[-1])))
        except Exception:
            pass
        ARCH[(sym, ym)] = rows
    return ARCH[(sym, ym)]


def binance_funding(sym, a, b):
    try:
        d = fapi_get("/fapi/v1/fundingRate", {"symbol": sym, "startTime": int(a * 1000), "endTime": int(b * 1000), "limit": 1000})
        if isinstance(d, list) and d:
            return sorted((x["fundingTime"] / 1000, float(x["fundingRate"])) for x in d)
    except RuntimeError:
        pass
    months = sorted({time.strftime("%Y-%m", time.gmtime(x)) for x in (a, b)})
    return sorted(r for ym in months for r in binance_month(sym, ym) if a <= r[0] <= b)


def gate_funding(sym, a, b):
    d = http_json("https://api.gateio.ws/api/v4/futures/usdt/funding_rate",
                  {"contract": sym, "from": int(a), "to": int(b), "limit": 1000})
    if not isinstance(d, list):
        raise RuntimeError("gate shape")
    return sorted((float(x["t"]), float(x["r"])) for x in d)


def bybit_bars(sym, a, b):
    d = http_json("https://api.bybit.com/v5/market/kline",
                  {"category": "linear", "symbol": sym, "interval": "60", "start": int(a * 1000), "end": int(b * 1000), "limit": 1000})
    if d.get("retCode") != 0:
        raise RuntimeError(f"bybit {d.get('retCode')}")
    return sorted((int(x[0]) / 1000, float(x[4])) for x in d["result"]["list"])


def gate_bars(sym, a, b):
    d = http_json("https://api.gateio.ws/api/v4/futures/usdt/candlesticks",
                  {"contract": sym, "from": int(a), "to": int(b), "interval": "1h"})
    if not isinstance(d, list):
        raise RuntimeError("gate shape")
    return sorted((float(x["t"]), float(x["c"])) for x in d)


def binance_bars(sym, a, b):
    d = fapi_get("/fapi/v1/klines", {"symbol": sym, "interval": "1h", "startTime": int(a * 1000), "endTime": int(b * 1000), "limit": 1000})
    if not isinstance(d, list):
        raise RuntimeError("binance shape")
    return sorted((x[0] / 1000, float(x[4])) for x in d)


BARS = {"bybit": (bybit_bars, "{p}{b}USDT"), "gate": (gate_bars, "{p}{b}_USDT"), "binance": (binance_bars, "{p}{b}USDT")}
VENUE = {"bybit": (bybit_funding, "{p}{b}USDT"), "binance": (binance_funding, "{p}{b}USDT"), "gate": (gate_funding, "{p}{b}_USDT")}


def fetch_trade(t):
    ts = t["ts"]
    a, b = ts - 3 * 86400, ts + 48 * 3600
    rec = {"key": t["key"], "ts": ts, "base": t["base"], "venues": {}, "errors": {}}
    for v in ("bybit", "gate", "binance"):
        if v not in t["venues"]:
            continue
        fn, pat = VENUE[v]
        for p in PREFIXES:
            sym = pat.format(p=p, b=t["base"])
            try:
                rows = fn(sym, a, b)
            except RuntimeError as e:
                rec["errors"][v] = str(e)
                rows = []
            time.sleep(0.15)
            if rows:
                rec["venues"][v] = {"symbol": sym, "prints": rows}
                rec["errors"].pop(v, None)
                break
        if v == "bybit" and "bybit" in rec["venues"]:
            try:
                rec["premium"] = bybit_premium(rec["venues"]["bybit"]["symbol"], ts - 7200, ts + 600)
            except RuntimeError as e:
                rec["errors"]["premium"] = str(e)
            time.sleep(0.15)
    return rec


def bars_trade(t):
    """1 h perp closes from entry-7 d to entry+1 h on the first venue that has them (bybit, gate, binance)."""
    ts = t["ts"]
    rec = {"key": t["key"], "ts": ts, "errors": {}}
    for v in ("bybit", "gate", "binance"):
        if v not in t["venues"]:
            continue
        fn, pat = BARS[v]
        for p in PREFIXES:
            sym = pat.format(p=p, b=t["base"])
            try:
                rows = fn(sym, ts - 7 * 86400, ts + 3600)
            except RuntimeError as e:
                rec["errors"][v] = str(e); rows = []
            time.sleep(0.15)
            if rows:
                rec.update(venue=v, symbol=sym, bars=rows); rec["errors"].pop(v, None)
                return rec
    return rec


def run_jobs(path, fn, label):
    done = set()
    if os.path.exists(path):
        for line in open(path):
            try:
                done.add(json.loads(line)["key"])
            except Exception:
                pass  # a half-written last line from a crash: refetched
    T = load_trades()
    todo = [t for t in T if t["key"] not in done]
    print(f"{len(T)} trades, {len(done)} already saved, {len(todo)} to fetch -> {path}", flush=True)
    with open(path, "a") as f:
        for i, t in enumerate(todo):
            t0 = time.time()
            rec = fn(t)
            rec["secs"] = round(time.time() - t0, 1)
            f.write(json.dumps(rec) + "\n"); f.flush(); os.fsync(f.fileno())
            print(f"[{i + 1}/{len(todo)}] {t['key']} {label(rec)} {rec['errors'] or ''}", flush=True)
    print(f"{os.path.basename(path)} DONE", flush=True)


def cmd_bars(args):
    os.makedirs(args.out, exist_ok=True)
    run_jobs(os.path.join(args.out, "bars.jsonl"), bars_trade, lambda r: f"{r.get('venue', 'none')}:{len(r.get('bars', []))} {r['secs']}s")


def cmd_fetch(args):
    os.makedirs(args.out, exist_ok=True)
    run_jobs(os.path.join(args.out, "fund.jsonl"), fetch_trade,
             lambda r: (",".join(f"{v}:{len(x['prints'])}" for v, x in r["venues"].items()) or "none") + f" {r['secs']}s")


# ---------------------------------------------------------------- signals
def interval_h(prints):
    if len(prints) < 2:
        return 8.0
    gaps = sorted(round((b[0] - a[0]) / 3600) for a, b in zip(prints, prints[1:]) if b[0] > a[0])
    g = gaps[len(gaps) // 2] if gaps else 8
    return float(g) if g in (1, 2, 4, 8) else 8.0


def per8(rate, ih):
    return rate * 8.0 / ih


def signals(rec):
    out = {}
    for v in ("bybit", "gate", "binance"):
        x = rec["venues"].get(v)
        if not x:
            continue
        pr = [tuple(p) for p in x["prints"]]
        ts = rec["ts"]
        before = [p for p in pr if p[0] <= ts + 60]
        after = [p for p in pr if ts + 60 < p[0] <= ts + 9 * 3600]
        day = [p for p in pr if ts + 60 < p[0] <= ts + 24 * 3600]
        ih_a = interval_h([p for p in pr if p[0] > ts]) if after else 8.0
        ih_b = interval_h(before) if len(before) >= 2 else ih_a
        s = {}
        if before:
            s["pre"] = per8(before[-1][1], ih_b)
        if after:
            s["first"] = per8(after[0][1], ih_a)
        if day:
            s["d1"] = statistics.mean(per8(p[1], ih_a) for p in day)
        out[v] = s
    pm = [p for p in rec.get("premium", []) if rec["ts"] - 3600 <= p[0] < rec["ts"]]
    if pm:
        P = statistics.mean(p[1] for p in pm)
        out.setdefault("bybit", {})["pred"] = P + max(-0.0005, min(0.0005, 0.0001 - P))
    comb = {}
    for k in ("pre", "first", "pred", "d1"):
        for v in ("bybit", "gate", "binance"):
            if k in out.get(v, {}):
                comb[k] = out[v][k]; comb[k + "_venue"] = v
                break
    return comb


# ---------------------------------------------------------------- stats
def ci90(x, n=2000, seed=7):
    if len(x) < 3:
        return (float("nan"), float("nan"))
    rnd = random.Random(seed)
    m = sorted(statistics.mean(rnd.choices(x, k=len(x))) for _ in range(n))
    return m[int(0.05 * n)], m[int(0.95 * n)]


def pct(v):
    return "   -  " if v is None or v != v else f"{v * 100:+6.1f}"


def summ(name, ts_list, trades, mid):
    x = [t["net"] for t in trades]
    if not x:
        return f"{name:24} n   0"
    w = sorted(t["worst"] for t in trades)
    lo, hi = ci90(x)
    h1 = [t["net"] for t in trades if t["ts"] < mid]; h2 = [t["net"] for t in trades if t["ts"] >= mid]
    xs = sorted(x)
    return (f"{name:24} n{len(x):4} mean{pct(statistics.mean(x))} med{pct(statistics.median(x))} win {sum(a > 0 for a in x) / len(x) * 100:3.0f}%"
            f" 90%[{pct(lo)},{pct(hi)}] p10{pct(xs[int(0.1 * len(xs))])} worst{pct(xs[0])} lose>20% {sum(a < -0.2 for a in x):2}"
            f" MAEmed{pct(w[len(w) // 2])} MAEp10{pct(w[int(0.1 * len(w))])}"
            f" H1{pct(statistics.mean(h1) if h1 else None)}({len(h1)}) H2{pct(statistics.mean(h2) if h2 else None)}({len(h2)})")


BUCKETS = [("< 0 (shorts pay)", -9, 0.0), ("0..0.01% (baseline)", -1e-12, 0.000100001), ("0.01..0.05%", 0.000100001, 0.0005), ("> 0.05%", 0.0005, 9)]
RULES = [("skip if > 0", 0.0), ("skip if > 0.01% (above baseline)", 0.000100001), ("skip if > 0.05%", 0.0005)]


def premove(bars, ts):
    """Perp move INTO entry from 1 h closes (bar open time + 1 h = close time): m6/m24/m72 = price at entry vs
    6/24/72 h before; m7d = vs the first bar in the 7 days before (new perps: since the perp opened)."""
    def px_at(t):
        c = [b[1] for b in bars if b[0] + 3600 <= t + 60]
        return c[-1] if c else None
    out = {}
    p0 = px_at(ts)
    if not p0:
        return out
    for k, h in (("m6", 6), ("m24", 24), ("m72", 72)):
        q = px_at(ts - h * 3600)
        if q and bars[0][0] + 3600 <= ts - h * 3600 + 60:
            out[k] = p0 / q - 1
    first = [b for b in bars if b[0] + 3600 <= ts + 60]
    if len(first) >= 2:
        out["m7d"] = p0 / first[0][1] - 1
    return out


def rule_lines(T, name, skip_fn, yrs, mid):
    skip = [t for t in T if skip_fn(t)]
    sk = set(id(t) for t in skip)
    keep = [t for t in T if id(t) not in sk]
    base_sum = sum(t["net"] for t in T)
    rnd = random.Random(11); flags = [(id(t) in sk, t["net"]) for t in T]; d = []
    for _ in range(2000):
        smp = rnd.choices(flags, k=len(flags)); d.append(-sum(n for s_, n in smp if s_))
    d.sort()
    g1 = -sum(t["net"] for t in skip if t["ts"] < mid); g2 = -sum(t["net"] for t in skip if t["ts"] >= mid)
    return [f"  {name:40} skips {len(skip):3} (their mean{pct(statistics.mean([t['net'] for t in skip]) if skip else None)},"
            f" lose>20% {sum(t['net'] < -0.2 for t in skip)})  base ${base_sum * 100 / yrs:,.0f}/yr -> ${sum(t['net'] for t in keep) * 100 / yrs:,.0f}/yr"
            f"  change ${-sum(t['net'] for t in skip) * 100 / yrs:+,.0f}/yr 90%[${d[100] * 100 / yrs:+,.0f}, ${d[1900] * 100 / yrs:+,.0f}]"
            f"  H1 ${g1 * 100 / (yrs / 2):+,.0f}/yr H2 ${g2 * 100 / (yrs / 2):+,.0f}/yr",
            "  " + summ("   kept", None, keep, mid)]


MOVE_BUCKETS = [("down > 20%", -9, -0.2), ("down 5..20%", -0.2, -0.05), ("flat +-5%", -0.05, 0.05), ("up 5..20%", 0.05, 0.2), ("up > 20%", 0.2, 9)]


def cmd_report(args):
    path = os.path.join(args.out, "fund.jsonl")
    recs = {}
    for line in open(path):
        try:
            r = json.loads(line); recs[r["key"]] = r
        except Exception:
            pass
    T = load_trades()
    yrs = (T[-1]["ts"] - T[0]["ts"]) / (365 * 86400)
    mid = T[len(T) // 2]["ts"]
    for t in T:
        t["sig"] = signals(recs[t["key"]]) if t["key"] in recs else {}
    bpath = os.path.join(args.out, "bars.jsonl")
    if os.path.exists(bpath):
        for line in open(bpath):
            try:
                r = json.loads(line)
            except Exception:
                continue
            t = next((x for x in T if x["key"] == r["key"]), None)
            if t is not None and r.get("bars"):
                t["sig"].update(premove(r["bars"], t["ts"]))
    L = [f"funding at entry vs 7-day listing short (net of 0.2% + 7-day funding), {len(T)} Bybit/Gate-shortable backtest trades,"
         f" {yrs:.2f} y, fetched {len(recs)}; rates per 8 h, + = longs pay; MAE = worst move against the short in the hold",
         f"halves split at {time.strftime('%Y-%m-%d', time.gmtime(mid))}", "", summ("BASE (all trades)", None, T, mid)]
    cov = {k: sum(k in t["sig"] for t in T) for k in ("pre", "first", "pred", "d1")}
    L.append("coverage: " + ", ".join(f"{k} {v}" for k, v in cov.items()))
    for k, label in (("pre", "PRE: last settled print before entry (causal)"), ("first", "FIRST: first settled print after entry"),
                     ("pred", "PRED: Bybit predicted rate at entry from premium index"), ("d1", "D1: mean first 24 h (LOOK-AHEAD, not a rule)")):
        sub = [t for t in T if k in t["sig"]]
        L += ["", f"=== {label}: n {len(sub)} ===", summ("  all with signal", None, sub, mid)]
        for name, lo, hi in BUCKETS:
            L.append(summ("  " + name, None, [t for t in sub if lo < t["sig"][k] <= hi] if lo > -9 else [t for t in sub if t["sig"][k] < hi], mid))
        if k == "d1":
            continue
        L.append(f"  skip rules (trades without the signal are kept); $/yr = $100 per trade (10% of a $1k book):")
        base_sum = sum(t["net"] for t in T)
        for name, thr in RULES:
            skip = [t for t in T if k in t["sig"] and t["sig"][k] > thr]
            keep = [t for t in T if t not in skip]
            gain = [-t["net"] for t in skip]
            # bootstrap the P&L change: resample the whole trade list, change = -(sum of skipped net)
            rnd = random.Random(11); flags = [(t in skip, t["net"]) for t in T]; d = []
            for _ in range(2000):
                smp = rnd.choices(flags, k=len(flags)); d.append(-sum(n for s, n in smp if s))
            d.sort()
            g1 = -sum(t["net"] for t in skip if t["ts"] < mid); g2 = -sum(t["net"] for t in skip if t["ts"] >= mid)
            L.append(f"  {name:34} skips {len(skip):3} (their mean{pct(statistics.mean([t['net'] for t in skip]) if skip else None)},"
                     f" lose>20% {sum(t['net'] < -0.2 for t in skip)})  base ${base_sum * 100 / yrs:,.0f}/yr -> ${sum(t['net'] for t in keep) * 100 / yrs:,.0f}/yr"
                     f"  change ${-sum(t['net'] for t in skip) * 100 / yrs:+,.0f}/yr 90%[${d[100] * 100 / yrs:+,.0f}, ${d[1900] * 100 / yrs:+,.0f}]"
                     f"  H1 ${g1 * 100 / (yrs / 2):+,.0f}/yr H2 ${g2 * 100 / (yrs / 2):+,.0f}/yr")
            L.append("  " + summ("   kept", None, keep, mid))
    mcov = {k: sum(k in t["sig"] for t in T) for k in ("m6", "m24", "m72", "m7d")}
    if any(mcov.values()):
        L += ["", "=== PRE-MOVE: perp price move INTO entry (1 h closes; causal) ===", "coverage: " + ", ".join(f"{k} {v}" for k, v in mcov.items())]
        for k in ("m24", "m72", "m7d", "m6"):
            sub = [t for t in T if k in t["sig"]]
            L += [f"-- {k} (n {len(sub)}) --"]
            for name, lo, hi in MOVE_BUCKETS:
                L.append(summ("  " + name, None, [t for t in sub if lo <= t["sig"][k] < hi], mid))
        L += ["", "=== COMBO: m24 direction x funding (above the 0.01% baseline or not) ==="]
        for fk in ("pre", "first", "pred"):
            L.append(f"-- funding signal {fk} --")
            for dn, dfn in (("m24 down", lambda m: m < 0), ("m24 up", lambda m: m >= 0)):
                for fn_, ffn in (("funding > 0.01%", lambda f: f > 0.000100001), ("funding <= 0.01%", lambda f: f <= 0.000100001)):
                    L.append(summ(f"  {dn}, {fn_}", None, [t for t in T if "m24" in t["sig"] and fk in t["sig"]
                                                         and dfn(t["sig"]["m24"]) and ffn(t["sig"][fk])], mid))
        L += ["", "=== PRE-MOVE / COMBO skip rules (trades without the signal are kept) ==="]
        hi_f = lambda t, k: k in t["sig"] and t["sig"][k] > 0.000100001
        for name, fn_ in (("skip if m24 < 0", lambda t: t["sig"].get("m24", 0) < 0),
                          ("skip if m24 < -5%", lambda t: t["sig"].get("m24", 0) < -0.05),
                          ("skip if m24 < -10%", lambda t: t["sig"].get("m24", 0) < -0.10),
                          ("skip if m72 < -10%", lambda t: t["sig"].get("m72", 0) < -0.10),
                          ("skip if m24 < 0 and pre > 0.01%", lambda t: t["sig"].get("m24", 0) < 0 and hi_f(t, "pre")),
                          ("skip if m24 < 0 and first > 0.01%", lambda t: t["sig"].get("m24", 0) < 0 and hi_f(t, "first")),
                          ("skip if m24 < 0 and pred > 0.01%", lambda t: t["sig"].get("m24", 0) < 0 and hi_f(t, "pred"))):
            L += rule_lines(T, name, fn_, yrs, mid)
    L += ["", "=== 20 worst trades ===", f"{'key':34}{'net':>7}{'MAE':>7}{'pre':>9}{'first':>9}{'pred':>9}{'d1':>9}{'m24':>8}{'m72':>8}"]
    for t in sorted(T, key=lambda t: t["net"])[:20]:
        s = t["sig"]
        L.append(f"{t['key']:34} {pct(t['net'])} {pct(t['worst'])}" + "".join(
            f"{(f'{s[k] * 100:+.4f}' if k in s else '-'):>9}" for k in ("pre", "first", "pred", "d1"))
                 + "".join(f"{(pct(s[k]) if k in s else '-'):>8}" for k in ("m24", "m72")))
    L += ["", "Bar: a skip rule is trusted only if the 90% range of its P&L change is above 0 and both halves gain."]
    txt = "\n".join(L)
    tmp = os.path.join(args.out, "report.txt.tmp"); open(tmp, "w").write(txt + "\n"); os.replace(tmp, os.path.join(args.out, "report.txt"))
    print(txt)


# ---------------------------------------------------------------- paper / live trades
def cmd_paper(args):
    rows = []
    for db in args.db.split(","):
        if not os.path.exists(db):
            print("no db", db); continue
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True); c.row_factory = sqlite3.Row
        live = {}
        try:
            for r in c.execute("SELECT * FROM live_positions"):
                live[r["paper_id"]] = dict(r)
        except sqlite3.Error:
            pass
        for p in c.execute("SELECT * FROM positions ORDER BY entry_ts"):
            p = dict(p)
            try:
                data = json.loads(p["data"] or "{}")
            except Exception:
                data = {}
            pred = (data.get("perps", {}).get(p["venue"]) or {}).get("funding_rate")
            fr = c.execute("SELECT ts, rate FROM funding WHERE position_id=? ORDER BY ts LIMIT 1", (p["id"],)).fetchone()
            px = p["exit_px"] or p["last_px"]
            move = (p["entry_px"] - px) / p["entry_px"] if px else None
            pnl = p["pnl_usd"] if p["pnl_usd"] is not None else (
                p["size_usd"] * move + (p["funding_usd"] or 0) - p["fees_usd"] if move is not None else None)
            lv = live.get(p["id"])
            rows.append({"db": os.path.basename(db), "id": p["id"], "base": p["base"], "group": p["group_name"], "venue": p["venue"],
                         "entry": time.strftime("%m-%d %H:%M", time.gmtime(p["entry_ts"])), "status": p["status"],
                         "pred": pred, "first": fr["rate"] if fr else None,
                         "ret": pnl / p["size_usd"] if pnl is not None and p["size_usd"] else None,
                         "live_status": lv and lv["status"], "live_ret": (lv["pnl_usd"] / lv["usd"]) if lv and lv["pnl_usd"] is not None and lv["usd"] else None})
    print(f"{'book':18}{'base':10}{'group':12}{'venue':8}{'entry':13}{'status':8}{'pred%':>9}{'first%':>9}{'ret%':>8}  live")
    for r in rows:
        f = lambda v: "-" if v is None else f"{v * 100:+.4f}"
        print(f"{r['db']:18}{r['base']:10}{r['group']:12}{r['venue']:8}{r['entry']:13}{r['status']:8}{f(r['pred']):>9}{f(r['first']):>9}"
              f"{pct(r['ret']):>8}  {r['live_status'] or ''} {pct(r['live_ret']) if r['live_ret'] is not None else ''}")
    for k in ("pred", "first"):
        print(f"\nby {k} (raw rate as the venue shows it, not per 8 h):")
        for name, lo, hi in BUCKETS:
            sub = [r["ret"] for r in rows if r[k] is not None and r["ret"] is not None and (r[k] < hi if lo == -9 else lo < r[k] <= hi)]
            if sub:
                print(f"  {name:22} n{len(sub):3} mean{pct(statistics.mean(sub))} med{pct(statistics.median(sub))} win {sum(a > 0 for a in sub) / len(sub) * 100:3.0f}% worst{pct(min(sub))}")
    tmp = args.out + ".tmp"; json.dump(rows, open(tmp, "w")); os.replace(tmp, args.out)
    print(f"\nwrote {args.out}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sp = ap.add_subparsers(dest="cmd", required=True)
    for n in ("fetch", "report", "bars"):
        s = sp.add_parser(n); s.add_argument("--out", default=os.path.expanduser("~/fundentry"))
    s = sp.add_parser("paper"); s.add_argument("--db", default="/data/shortbook.db,/data/shortbook_r3.db")
    s.add_argument("--out", default="/data/fundentry_paper.json")
    a = ap.parse_args(argv)
    {"fetch": cmd_fetch, "report": cmd_report, "paper": cmd_paper, "bars": cmd_bars}[a.cmd](a)


if __name__ == "__main__":
    main()
