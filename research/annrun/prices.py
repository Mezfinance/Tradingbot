"""Step 2 of the announcement -> listing run-up study: listing times + prices on the pre-existing venue.

Reads <ann>/ann_*.json from fetch_ann.py and writes one JSON line per event to --out (resumable):
  {key, venue, market, sym, ann_ts, title, list_ts, list_open, list_open_usd, pre_listed, stated_ts,
   ref: {name, kind cex|dex, vol24_usd, ratio}, refs_seen [...], m1_ann [[t,o,h,l,c,qv]...], m1_list [...],
   h1 [[t,o,h,l,c,qv]...] (ann-24h .. listing+2h), s1_ann / s1_list (Binance spot 1 s, when the ref is Binance spot)}
Prices are the ref venue's candles in USD(T). No orders, no keys (the X step is in fetch_ann.py).

  python prices.py --probe                         # every fetcher on one known case; prints counts + first rows
  python prices.py --ann /tmp/ann --out /tmp/ann/events.jsonl [--max-lead-d 30] [--limit N] [--resume]

Listing time = first candle on the announcing venue's new market after the notice (1 h search over
--max-lead-d days, then 1 m inside that hour). pre_listed = that market already had candles in the 3 days
before the notice (not a new listing, e.g. a relaunch or a margin/earn add): kept but flagged.
Reference venue = the USD-priced CEX market with the most 24 h quote volume before the notice among Binance
spot/perp, Bybit spot/perp, OKX spot/swap, Coinbase, KuCoin, MEXC, Gate (Gate: hourly only), excluding the
announcing market; no CEX -> the deepest DexScreener pair with that base symbol, priced on GeckoTerminal
minute candles (kind 'dex'). A ref whose price at the notice differs from the new market's first price by
more than 3x is treated as a different token with the same ticker and skipped.
"""
import argparse, json, os, sys, time, datetime as dt, urllib.parse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fetch_ann import get, iso  # noqa: E402

M, H = 60, 3600
PAUSE = 0.12


def _get(url, params=None):
    time.sleep(PAUSE)
    try:
        return get(url, params, tries=3)
    except Exception:  # noqa: BLE001
        return None


def isoz(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


# ---------------------------------------------------------------- candle fetchers: (sym, a, b, iv) -> asc rows
# rows = [t_open_s, o, h, l, c, quote_volume]; iv in {"1s","1m","1h"}
def binance_spot(sym, a, b, iv, quote="USDT"):
    out, t = [], int(a * 1000)
    while t < b * 1000:
        d = _get("https://data-api.binance.vision/api/v3/klines",
                 {"symbol": sym + quote, "interval": iv, "startTime": t, "endTime": int(b * 1000), "limit": 1000})
        if not isinstance(d, list) or not d:
            break
        out += [[x[0] / 1000, float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[7])] for x in d]
        t = d[-1][0] + 1
        if len(d) < 1000:
            break
    return out


def binance_perp(sym, a, b, iv):
    for pre, mult in (("", 1), ("1000", 1000)):
        out, t = [], int(a * 1000)
        while t < b * 1000:
            d = _get("https://fapi.binance.com/fapi/v1/klines",
                     {"symbol": pre + sym + "USDT", "interval": iv, "startTime": t, "endTime": int(b * 1000), "limit": 1500})
            if not isinstance(d, list) or not d:
                break
            out += [[x[0] / 1000, float(x[1]) / mult, float(x[2]) / mult, float(x[3]) / mult, float(x[4]) / mult,
                     float(x[7])] for x in d]
            t = d[-1][0] + 1
            if len(d) < 1500:
                break
        if out:
            return out
    return []


def _bybit(cat, sym, a, b, iv):
    step = {"1m": M, "1h": H}[iv]
    out, s = [], int(a)
    for pre, mult in (("", 1), ("1000", 1000)):
        out, s = [], int(a)
        while s < b:
            e = min(b, s + 999 * step)
            d = _get("https://api.bybit.com/v5/market/kline",
                     {"category": cat, "symbol": pre + sym + "USDT", "interval": {"1m": "1", "1h": "60"}[iv],
                      "start": s * 1000, "end": int(e * 1000), "limit": 1000})
            rows = ((d or {}).get("result") or {}).get("list") or []
            out += [[int(x[0]) / 1000, float(x[1]) / mult, float(x[2]) / mult, float(x[3]) / mult, float(x[4]) / mult,
                     float(x[6])] for x in rows]
            s = e + step
        if out or cat == "spot":
            break
    return sorted({r[0]: r for r in out if a <= r[0] <= b}.values())


def bybit_spot(sym, a, b, iv):
    return _bybit("spot", sym, a, b, iv)


def bybit_perp(sym, a, b, iv):
    return _bybit("linear", sym, a, b, iv)


def _okx(inst, a, b, iv):
    out, after = [], int(b * 1000) + 1
    for _ in range(400):
        d = _get("https://www.okx.com/api/v5/market/history-candles",
                 {"instId": inst, "bar": {"1m": "1m", "1h": "1H"}[iv], "after": after, "limit": 100})
        rows = (d or {}).get("data") or []
        if not rows:
            break
        out += [[int(x[0]) / 1000, float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[7])] for x in rows]
        after = int(rows[-1][0])
        if after / 1000 <= a:
            break
    return sorted({r[0]: r for r in out if a <= r[0] <= b}.values())


def okx_spot(sym, a, b, iv):
    return _okx(f"{sym}-USDT", a, b, iv) or _okx(f"{sym}-USDC", a, b, iv)


def okx_swap(sym, a, b, iv):
    return _okx(f"{sym}-USDT-SWAP", a, b, iv)


def coinbase(sym, a, b, iv):
    g = {"1m": M, "1h": H}[iv]
    out, s = [], int(a)
    while s < b:
        e = min(b, s + 299 * g)
        d = _get(f"https://api.exchange.coinbase.com/products/{sym}-USD/candles",
                 {"granularity": g, "start": isoz(s), "end": isoz(e)})
        if isinstance(d, list):   # [time, low, high, open, close, volume(base)]
            out += [[x[0], float(x[3]), float(x[2]), float(x[1]), float(x[4]), float(x[5]) * float(x[4])] for x in d]
        elif d is None and s == int(a):
            return []
        s = e + g
    return sorted({r[0]: r for r in out if a <= r[0] <= b}.values())


def kucoin(sym, a, b, iv):
    step = {"1m": M, "1h": H}[iv]
    out, e = [], int(b)
    while e > a:
        s = max(int(a), e - 1499 * step)
        d = _get("https://api.kucoin.com/api/v1/market/candles",
                 {"symbol": f"{sym}-USDT", "type": {"1m": "1min", "1h": "1hour"}[iv], "startAt": s, "endAt": e})
        rows = (d or {}).get("data") or []
        if not rows:
            break   # [time, open, close, high, low, volume, turnover]
        out += [[int(x[0]), float(x[1]), float(x[3]), float(x[4]), float(x[2]), float(x[6])] for x in rows]
        e = s - step
    return sorted({r[0]: r for r in out if a <= r[0] <= b}.values())


def mexc(sym, a, b, iv):
    step = {"1m": M, "1h": H}[iv]
    out, s = [], int(a)
    while s < b:
        e = min(b, s + 999 * step)
        d = _get("https://api.mexc.com/api/v3/klines",
                 {"symbol": sym + "USDT", "interval": {"1m": "1m", "1h": "60m"}[iv], "startTime": s * 1000,
                  "endTime": int(e * 1000), "limit": 1000})
        if isinstance(d, list):
            out += [[x[0] / 1000, float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[7])] for x in d]
        s = e + step
    return sorted({r[0]: r for r in out if a <= r[0] <= b}.values())


def gate(sym, a, b, iv):
    if iv != "1h":
        return []   # Gate only serves ~10,000 points back, so 1 m history is too short; hourly only
    d = _get("https://api.gateio.ws/api/v4/spot/candlesticks",
             {"currency_pair": f"{sym}_USDT", "interval": "1h", "from": int(a), "to": int(b)})
    if not isinstance(d, list):
        return []   # [t, quote_vol, close, high, low, open, base_vol, closed]
    return [[int(x[0]), float(x[5]), float(x[3]), float(x[4]), float(x[2]), float(x[1])] for x in d if isinstance(x, list)]


def _krw(base, sym, a, b, iv):
    unit = {"1m": 1, "1h": 60}[iv]
    out, to = [], b
    for _ in range(200):
        d = _get(f"{base}/v1/candles/minutes/{unit}", {"market": f"KRW-{sym}", "to": isoz(to) + "Z", "count": 200})
        if not isinstance(d, list) or not d:
            break
        for x in d:
            t = dt.datetime.fromisoformat(x["candle_date_time_utc"]).replace(tzinfo=dt.timezone.utc).timestamp()
            out.append([t, x["opening_price"], x["high_price"], x["low_price"], x["trade_price"], x["candle_acc_trade_price"]])
        to = min(r[0] for r in out)
        if to <= a or len(d) < 200:
            break
    return sorted({r[0]: r for r in out if a <= r[0] <= b}.values())


def upbit(sym, a, b, iv):
    return _krw("https://api.upbit.com", sym, a, b, iv)


def bithumb(sym, a, b, iv):
    return _krw("https://api.bithumb.com", sym, a, b, iv)


USD_REFS = {"binance_spot": binance_spot, "binance_perp": binance_perp, "bybit_perp": bybit_perp,
            "bybit_spot": bybit_spot, "okx_spot": okx_spot, "okx_swap": okx_swap, "coinbase": coinbase,
            "kucoin": kucoin, "mexc": mexc, "gate": gate}
LISTING = {("binance", "spot"): "binance_spot", ("binance", "perp"): "binance_perp", ("bybit", "spot"): "bybit_spot",
           ("bybit", "perp"): "bybit_perp", ("okx", "spot"): "okx_spot", ("okx", "perp"): "okx_swap",
           ("upbit", "krw"): "upbit", ("bithumb", "krw"): "bithumb", ("coinbase", "spot"): "coinbase"}
FETCH = dict(USD_REFS, upbit=upbit, bithumb=bithumb)
GT_NET = {"solana": "solana", "ethereum": "eth", "bsc": "bsc", "base": "base", "arbitrum": "arbitrum",
          "polygon": "polygon_pos", "avalanche": "avax", "sui": "sui-network", "ton": "ton", "tron": "tron",
          "optimism": "optimism", "sonic": "sonic", "hyperevm": "hyperevm", "abstract": "abstract", "bera": "berachain"}


def usdkrw(ts):
    d = upbit("USDT", ts - 2 * H, ts + H, "1h")
    return d[-1][4] if d else None


def dex_ref(sym, a, b):
    d = _get("https://api.dexscreener.com/latest/dex/search", {"q": sym})
    pairs = [p for p in (d or {}).get("pairs") or [] if (p.get("baseToken") or {}).get("symbol", "").upper() == sym
             and p.get("chainId") in GT_NET and (p.get("pairCreatedAt") or 0) / 1000 < a - 86400]
    if not pairs:
        return None, []
    p = max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
    net, addr = GT_NET[p["chainId"]], p["pairAddress"]
    out, before = [], int(b)
    for _ in range(12):
        time.sleep(2.1)   # GeckoTerminal free API ~30 calls/min
        r = _get(f"https://api.geckoterminal.com/api/v2/networks/{net}/pools/{addr}/ohlcv/minute",
                 {"aggregate": 1, "before_timestamp": before, "limit": 1000, "currency": "usd"})
        rows = (((r or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        if not rows:
            break   # [t, o, h, l, c, volume_usd]
        out += [[int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])] for x in rows]
        before = min(int(x[0]) for x in rows)
        if before <= a:
            break
    meta = {"name": f"dex:{p['chainId']}:{p.get('dexId')}", "pair": addr, "liq_usd": (p.get("liquidity") or {}).get("usd")}
    return meta, sorted({r[0]: r for r in out if a <= r[0] <= b}.values())


# ---------------------------------------------------------------- events
def first_trade(name, sym, ann, max_lead_d):
    f = FETCH[name]
    before = f(sym, ann - 3 * 86400, ann - 2 * H, "1h") or f(sym, ann - H, ann - 2 * M, "1m")
    hrs = f(sym, ann - H, ann + max_lead_d * 86400, "1h")
    hrs = [r for r in hrs if r[0] >= ann - H and r[5] > 0] or [r for r in hrs if r[0] >= ann - H]
    if not hrs:
        return None
    h0 = hrs[0][0]
    mins = [r for r in f(sym, h0, h0 + H, "1m") if r[0] >= ann - M]
    first = mins[0] if mins else hrs[0]
    closes = sorted(r[4] for r in (mins[:5] or hrs[:1]))
    return {"list_ts": first[0], "list_open": first[1], "list_px": closes[len(closes) // 2],
            "pre_listed": bool(before), "list_res": "1m" if mins else "1h"}


def events_from(ann_dir):
    ev = {}
    for v in ("binance", "bybit", "okx", "upbit", "bithumb", "coinbase"):
        p = os.path.join(ann_dir, f"ann_{v}.json")
        if not os.path.exists(p):
            continue
        for r in json.load(open(p)):
            t = r["title"]
            if any(w in t for w in ("TradFi", "Stock", "stock", "Pre-Market", "Pre-market")):
                continue
            if v == "coinbase":
                markets = ["spot"]
            elif v == "binance":   # 'Binance Will List X on Binance Alpha and Binance Futures' etc.
                markets = (["perp"] if "Futures" in t else []) + \
                          (["spot"] if "Will List" in t and "Alpha" not in t and "Futures" not in t else [])
                if not markets and r["kind"] in ("spot", "perp"):
                    markets = [r["kind"]]
            elif r["kind"] in ("spot", "perp", "krw"):
                markets = [r["kind"]]
            else:
                continue
            for market, s in [(m, x) for m in markets for x in (r.get("syms") or [])]:
                if s in ("USDT", "USDC", "USD", "KRW", "BTC", "ETH", "FDUSD", "USD1", "EUR"):
                    continue
                k = (v, market, s)
                stated = None
                for x in r.get("raw_times") or []:
                    ts = dt.datetime.strptime(x, "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc).timestamp()
                    if ts >= r["ts"] - 60 and (stated is None or ts < stated):
                        stated = ts
                if k not in ev or r["ts"] < ev[k]["ann_ts"]:
                    ev[k] = {"key": f"{v}:{market}:{s}:{int(r['ts'])}", "venue": v, "market": market, "sym": s,
                             "ann_ts": r["ts"], "title": t[:200], "stated_ts": stated}
    # a symbol can be announced again years later; ev keeps the earliest notice per (venue, market, sym)
    return sorted(ev.values(), key=lambda e: e["ann_ts"])


def pick_ref(e, lst):
    ann, out, seen = e["ann_ts"], None, []
    skip = LISTING.get((e["venue"], e["market"]))
    for name, f in USD_REFS.items():
        if name == skip:
            continue
        h = f(e["sym"], ann - 86400, ann - 1, "1h")
        if not h or h[-1][0] < ann - 3 * H:
            continue
        seen.append({"name": name, "vol24_usd": round(sum(r[5] for r in h)), "px_ann": h[-1][4]})
    for s in sorted(seen, key=lambda s: -s["vol24_usd"]):
        s["ratio"] = same_moment_ratio(USD_REFS[s["name"]], e["sym"], lst)
        if s["ratio"] is not None and 1 / RATIO_BAND <= s["ratio"] <= RATIO_BAND:
            out = dict(s, kind="cex")
            break
    return out, seen


RATIO_BAND = 1.5


def same_moment_ratio(f, sym, lst):
    """New market's median first-5-minute close / the ref's median close over the same minutes (USD)."""
    l0 = lst["list_ts"]
    rows = f(sym, l0 - M, l0 + 5 * M, "1m") if f is not gate else f(sym, l0 - H, l0 + H, "1h")
    if not rows or not lst.get("list_px_usd"):
        return None
    c = sorted(r[4] for r in rows)
    return lst["list_px_usd"] / c[len(c) // 2]


def build(e, max_lead_d):
    lname = LISTING.get((e["venue"], e["market"]))
    lst = first_trade(lname, e["sym"], e["ann_ts"], max_lead_d) if lname else None
    if not lst:
        return dict(e, status="no_listing_found")
    lst["list_open_usd"], lst["list_px_usd"] = lst["list_open"], lst["list_px"]
    if e["venue"] in ("upbit", "bithumb"):
        k = usdkrw(lst["list_ts"])
        lst["list_open_usd"] = lst["list_open"] / k if k else None
        lst["list_px_usd"] = lst["list_px"] / k if k else None
    e = dict(e, **lst)
    if e["list_ts"] <= e["ann_ts"]:
        return dict(e, status="notice_after_listing")
    if e["pre_listed"]:
        return dict(e, status="pre_listed")   # the market already traded: not a new listing, no prices fetched
    ref, seen = pick_ref(e, lst)
    e["refs_seen"] = seen
    a0, l0 = e["ann_ts"], e["list_ts"]
    if ref:
        f = USD_REFS[ref["name"]]
        e["ref"] = ref
        e["h1"] = f(e["sym"], a0 - 86400, l0 + 2 * H, "1h")
        e["m1_ann"] = f(e["sym"], a0 - 30 * M, min(l0, a0 + 2 * H) + 5 * M, "1m")
        e["m1_list"] = f(e["sym"], max(a0, l0 - 60 * M), l0 + 60 * M, "1m")
        if ref["name"] == "binance_spot":
            e["s1_ann"] = binance_spot(e["sym"], a0 - 30, a0 + 600, "1s")
            e["s1_list"] = binance_spot(e["sym"], l0 - 60, l0 + 300, "1s")
    else:
        meta, rows = dex_ref(e["sym"], a0 - 86400, l0 + 60 * M)
        if meta and rows:
            at = sorted(r[4] for r in rows if l0 - M <= r[0] <= l0 + 5 * M)
            ratio = (lst["list_px_usd"] / at[len(at) // 2]) if at and lst.get("list_px_usd") else None
            if ratio is not None and 1 / RATIO_BAND <= ratio <= RATIO_BAND:
                e["ref"] = dict(meta, kind="dex", ratio=ratio)
                e["m1_ann"] = [r for r in rows if a0 - 30 * M <= r[0] <= min(l0, a0 + 2 * H) + 5 * M]
                e["m1_list"] = [r for r in rows if max(a0, l0 - 60 * M) <= r[0] <= l0 + 60 * M]
                e["h1"] = []
            else:
                e["dex_rejected"] = dict(meta, ratio=ratio)
    e["status"] = "ok" if e.get("ref") else "no_ref"
    return e


def probe():
    ts = 1796380438   # Bybit FETUSDT perp notice (2026-12-04), FET trades on Binance spot
    a, b = ts - 2 * H, ts + 10 * M
    for name, f in FETCH.items():
        sym = "FET"
        try:
            h = f(sym, a - 3 * 86400, a, "1h")
            m = f(sym, a, b, "1m")
            print(f"  {name:13} 1h {len(h):3} rows  1m {len(m):3} rows  first 1m {m[0] if m else None}", flush=True)
        except Exception as ex:  # noqa: BLE001
            print(f"  {name:13} FAILED {ex}", flush=True)
    s = binance_spot("FET", ts - 10, ts + 10, "1s")
    print(f"  binance 1s recent: {len(s)} rows {s[:1]}")
    s = binance_spot("BTC", 1735689600, 1735689620, "1s")
    print(f"  binance 1s 2025-01-01 (history check): {len(s)} rows {s[:1]}")
    print("  first_trade bybit_perp FET:", first_trade("bybit_perp", "FET", ts - 600, 2))
    meta, rows = dex_ref("FET", ts - 3 * H, ts)
    print("  dex ref FET:", meta, len(rows), rows[:1])
    print("  usdkrw:", usdkrw(ts))
    for name in ("upbit", "bithumb"):
        m = FETCH[name]("BTC", ts - 3 * H, ts, "1m")
        print(f"  {name} KRW-BTC 1m last 3h: {len(m)} rows (expect ~180) first {m[:1]}")
    lst = first_trade("bybit_perp", "FET", ts - 600, 2)
    lst["list_px_usd"] = lst["list_px"]
    print("  same-moment ratio bybit_perp FET vs binance_spot (expect ~1.0):", same_moment_ratio(binance_spot, "FET", lst))
    if meta and rows:
        at = sorted(r[4] for r in rows)
        print("  dex FET ratio (expect outside 0.67-1.5 = rejected):", lst["list_px"] / at[len(at) // 2])


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--ann", default="/tmp/ann")
    ap.add_argument("--out", default="/tmp/ann/events.jsonl")
    ap.add_argument("--max-lead-d", type=float, default=30)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--resume", action="store_true")
    a = ap.parse_args(argv)
    if a.probe:
        probe()
        print("done")
        return
    evs = events_from(a.ann)
    done = set()
    if a.resume and os.path.exists(a.out):
        done = {json.loads(l)["key"] for l in open(a.out) if l.strip()}
    elif os.path.exists(a.out):
        raise SystemExit(f"{a.out} exists: pass --resume or delete it")
    from collections import Counter
    print("events", len(evs), dict(Counter((e["venue"], e["market"]) for e in evs)), "already done", len(done), flush=True)
    st = Counter()
    with open(a.out, "a") as fo:
        for i, e in enumerate(evs):
            if a.limit and i >= a.limit:
                break
            if e["key"] in done:
                continue
            try:
                r = build(e, a.max_lead_d)
            except Exception as ex:  # noqa: BLE001
                r = dict(e, status=f"error {type(ex).__name__}: {str(ex)[:120]}")
            fo.write(json.dumps(r) + "\n")
            fo.flush()
            st[r["status"].split(":")[0]] += 1
            if i % 10 == 0:
                print(f"  {i}/{len(evs)} {iso(e['ann_ts'])} {e['venue']}:{e['market']}:{e['sym']} -> {r['status']}"
                      f" ref {(r.get('ref') or {}).get('name')}  totals {dict(st)}", flush=True)
    print("totals", dict(st))
    print("done", flush=True)


if __name__ == "__main__":
    sys.exit(main())
