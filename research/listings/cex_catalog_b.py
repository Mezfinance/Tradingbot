"""Part 2b: exchanges without a published listing time: first daily candle of each market (Coinbase USD/USDC,
Upbit KRW, KuCoin USDT). Checkpointed to cex/catalog_b.json."""
from s1env import CA, ALL, EXTRA, wanted
import httpx, json, time, datetime as dt
c = httpx.Client(timeout=30, verify=CA, follow_redirects=True)
try: out = json.load(open("cex/catalog_b.json"))
except Exception: out = {}
def get(url, params=None):
    for a in range(5):
        try:
            r = c.get(url, params=params)
            if r.status_code == 429: time.sleep(2 * (a + 1)); continue
            return r.json() if r.status_code == 200 else None
        except Exception: time.sleep(2)
    return None
def iso(ts): return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
START = 1704067200  # 2024-01-01: anything trading before then is an old listing
# Coinbase: daily candles in 300-day windows from 2024-01-01 forward; first non-empty = listing day
for p in get("https://api.exchange.coinbase.com/products") or []:
    if p["quote_currency"] not in ("USD", "USDC") or f"coinbase:{p['id']}" in out: continue
    first = None
    t = START
    while t < time.time() and first is None:
        d = get(f"https://api.exchange.coinbase.com/products/{p['id']}/candles",
                {"granularity": 86400, "start": iso(t), "end": iso(t + 299 * 86400)}); time.sleep(0.15)
        if d: first = min(x[0] for x in d)
        t += 299 * 86400
    out[f"coinbase:{p['id']}"] = {"exchange": "coinbase", "base": p["base_currency"], "quote": p["quote_currency"],
                                  "symbol": p["id"], "first_day": first, "status": p.get("status")}
    if len(out) % 50 == 0: json.dump(out, open("cex/catalog_b.json", "w")); print("coinbase", len(out), flush=True)
json.dump(out, open("cex/catalog_b.json", "w"))
# Upbit KRW: page daily candles backwards (200 per call) until the start of history
for m in get("https://api.upbit.com/v1/market/all") or []:
    if not m["market"].startswith("KRW-") or f"upbit:{m['market']}" in out: continue
    to, first = None, None
    for _ in range(6):
        d = get("https://api.upbit.com/v1/candles/days", {"market": m["market"], "count": 200, **({"to": to} if to else {})})
        time.sleep(0.12)
        if not d: break
        first = d[-1]["candle_date_time_utc"]
        if len(d) < 200: break
        to = first.replace("T", " ")
    ts = dt.datetime.strptime(first, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp() if first else None
    out[f"upbit:{m['market']}"] = {"exchange": "upbit", "base": m["market"][4:], "quote": "KRW", "symbol": m["market"],
                                   "first_day": ts, "complete": True}
    if len(out) % 50 == 0: json.dump(out, open("cex/catalog_b.json", "w")); print("upbit", len(out), flush=True)
json.dump(out, open("cex/catalog_b.json", "w"))
# Extra listing venues (S1_EXTRA_VENUES, expansion run only). Same idea: first daily candle of each market.
def first_by_windows(fetch, span_d=200):
    """fetch(start_ts, end_ts) -> list of candle open times (s). Walk forward from START; first non-empty window wins."""
    t = START
    while t < time.time():
        ts = fetch(t, t + span_d * 86400)
        if ts: return min(ts)
        t += span_d * 86400
    return None
if "bithumb" in EXTRA:  # Bithumb v1 API is Upbit-compatible (market/all, candles/days)
    for m in get("https://api.bithumb.com/v1/market/all") or []:
        if not m["market"].startswith("KRW-") or f"bithumb:{m['market']}" in out: continue
        to, first = None, None
        for _ in range(6):
            d = get("https://api.bithumb.com/v1/candles/days", {"market": m["market"], "count": 200, **({"to": to} if to else {})})
            time.sleep(0.12)
            if not d or not isinstance(d, list): break
            first = d[-1]["candle_date_time_utc"]
            if len(d) < 200: break
            to = first.replace("T", " ")
        ts = dt.datetime.strptime(first, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp() if first else None
        out[f"bithumb:{m['market']}"] = {"exchange": "bithumb", "base": m["market"][4:], "quote": "KRW", "symbol": m["market"],
                                         "first_day": ts}
        if len(out) % 50 == 0: json.dump(out, open("cex/catalog_b.json", "w")); print("bithumb", len(out), flush=True)
    json.dump(out, open("cex/catalog_b.json", "w"))
if "bybit" in EXTRA:  # Bybit spot USDT pairs; kline list is newest first, rows [start ms, o, h, l, c, vol, turnover]
    d = get("https://api.bybit.com/v5/market/instruments-info", {"category": "spot"}) or {}
    for it in (d.get("result") or {}).get("list") or []:
        if it.get("quoteCoin") != "USDT" or f"bybit:{it['symbol']}" in out: continue
        def fb(a, b, sym=it["symbol"]):
            k = get("https://api.bybit.com/v5/market/kline", {"category": "spot", "symbol": sym, "interval": "D",
                                                              "start": int(a * 1000), "end": int(b * 1000), "limit": 1000})
            time.sleep(0.1)
            return [int(r[0]) / 1000 for r in ((k or {}).get("result") or {}).get("list") or []]
        out[f"bybit:{it['symbol']}"] = {"exchange": "bybit", "base": it["baseCoin"], "quote": "USDT", "symbol": it["symbol"],
                                        "first_day": first_by_windows(fb), "status": it.get("status")}
        if len(out) % 50 == 0: json.dump(out, open("cex/catalog_b.json", "w")); print("bybit", len(out), flush=True)
    json.dump(out, open("cex/catalog_b.json", "w"))
if "kucoin" in EXTRA:  # KuCoin spot USDT pairs; candles newest first, rows [time s, o, c, h, l, vol, turnover], <= 1500
    d = get("https://api.kucoin.com/api/v2/symbols") or {}
    for it in d.get("data") or []:
        if it.get("quoteCurrency") != "USDT" or f"kucoin:{it['symbol']}" in out: continue
        def fk(a, b, sym=it["symbol"]):
            k = get("https://api.kucoin.com/api/v1/market/candles", {"symbol": sym, "type": "1day", "startAt": int(a), "endAt": int(b)})
            time.sleep(0.12)
            return [int(r[0]) for r in (k or {}).get("data") or []]
        out[f"kucoin:{it['symbol']}"] = {"exchange": "kucoin", "base": it["baseCurrency"], "quote": "USDT", "symbol": it["symbol"],
                                         "first_day": first_by_windows(fk), "status": it.get("enableTrading")}
        if len(out) % 50 == 0: json.dump(out, open("cex/catalog_b.json", "w")); print("kucoin", len(out), flush=True)
    json.dump(out, open("cex/catalog_b.json", "w"))
if "mexc" in EXTRA:  # MEXC spot USDT pairs (current list only); exchangeInfo has no listing time
    d = get("https://api.mexc.com/api/v3/exchangeInfo") or {}
    for it in d.get("symbols") or []:
        if it.get("quoteAsset") != "USDT" or f"mexc:{it['symbol']}" in out: continue
        def fm(a, b, sym=it["symbol"]):
            k = get("https://api.mexc.com/api/v3/klines", {"symbol": sym, "interval": "1d", "startTime": int(a * 1000), "endTime": int(b * 1000), "limit": 1000})
            time.sleep(0.1)
            return [int(r[0]) / 1000 for r in (k if isinstance(k, list) else [])]
        out[f"mexc:{it['symbol']}"] = {"exchange": "mexc", "base": it["baseAsset"], "quote": "USDT", "symbol": it["symbol"],
                                      "first_day": first_by_windows(fm), "status": it.get("status")}
        if len(out) % 50 == 0: json.dump(out, open("cex/catalog_b.json", "w")); print("mexc", len(out), flush=True)
    json.dump(out, open("cex/catalog_b.json", "w"))
print("done", len(out), flush=True)
