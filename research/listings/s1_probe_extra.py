"""Probe for the Strategy 1 expansion run (s1_expand.sh): one call per data source the chain uses, printing OK/FAIL
and the shape the scripts expect. Run on the Fly helper (syd) before the full run; ~1 min, public endpoints only."""
import httpx, time, datetime as dt
from s1env import CA
c = httpx.Client(timeout=30, verify=CA, follow_redirects=True)
DAY0 = int(dt.datetime(2025, 6, 1, tzinfo=dt.timezone.utc).timestamp())


def probe(name, fn):
    try:
        print(f"OK   {name}: {fn()}", flush=True)
    except Exception as e:
        print(f"FAIL {name}: {type(e).__name__}: {str(e)[:200]}", flush=True)


def j(url, params=None):
    r = c.get(url, params=params)
    r.raise_for_status()
    return r.json()


# --- sources the original chain already used
probe("binance spot klines", lambda: len(j("https://data-api.binance.vision/api/v3/klines", {"symbol": "BTCUSDT", "interval": "1h", "limit": 3})))
probe("binance S3 listing", lambda: "IsTruncated" in c.get("https://s3-ap-northeast-1.amazonaws.com/data.binance.vision", params={"delimiter": "/", "prefix": "data/spot/daily/klines/", "max-keys": 2}).text)
probe("okx spot instruments", lambda: len(j("https://www.okx.com/api/v5/public/instruments?instType=SPOT")["data"]))
probe("gate spot pairs", lambda: len(j("https://api.gateio.ws/api/v4/spot/currency_pairs")))
probe("bitget spot symbols", lambda: len(j("https://api.bitget.com/api/v2/spot/public/symbols")["data"]))
probe("coinbase products", lambda: len(j("https://api.exchange.coinbase.com/products")))
probe("upbit markets", lambda: len(j("https://api.upbit.com/v1/market/all")))
probe("gate futures", lambda: len(j("https://api.gateio.ws/api/v4/futures/usdt/contracts")))
probe("mexc futures", lambda: len(j("https://contract.mexc.com/api/v1/contract/detail")["data"]))
probe("kucoin futures", lambda: len(j("https://api-futures.kucoin.com/api/v1/contracts/active")["data"]))
probe("aster futures", lambda: len(j("https://fapi.asterdex.com/fapi/v1/exchangeInfo")["symbols"]))
probe("hyperliquid meta", lambda: len(c.post("https://api.hyperliquid.xyz/info", json={"type": "meta"}).json()["universe"]))
probe("bybit public trade files", lambda: c.get("https://public.bybit.com/trading/").status_code)
probe("binance funding archive", lambda: c.get("https://data.binance.vision/data/futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2025-06.zip").status_code)

# --- new listing venues (expect: market count, then a list of daily candles whose first item has the fields used)
def bithumb():
    m = j("https://api.bithumb.com/v1/market/all")
    krw = [x["market"] for x in m if x["market"].startswith("KRW-")]
    d = j("https://api.bithumb.com/v1/candles/days", {"market": "KRW-BTC", "count": 3})
    h = j("https://api.bithumb.com/v1/candles/minutes/60", {"market": "KRW-BTC", "count": 2, "to": "2025-06-01 00:00:00"})
    return f"{len(krw)} KRW markets; day row keys {sorted(d[0])[:6]}...; 1h at 2025-06-01: {[x['candle_date_time_utc'] for x in h]}"
probe("bithumb (new)", bithumb)

def bybit():
    ins = j("https://api.bybit.com/v5/market/instruments-info", {"category": "spot"})["result"]["list"]
    usdt = [x for x in ins if x.get("quoteCoin") == "USDT"]
    k = j("https://api.bybit.com/v5/market/kline", {"category": "spot", "symbol": "BTCUSDT", "interval": "60", "start": DAY0 * 1000, "end": (DAY0 + 3 * 3600) * 1000, "limit": 1000})["result"]["list"]
    return f"{len(usdt)} USDT spot pairs; 1h 2025-06-01 00-03 UTC: {[dt.datetime.fromtimestamp(int(r[0]) / 1000, dt.timezone.utc).strftime('%H:%M') for r in k]} close {k[0][4]}"
probe("bybit spot (new)", bybit)

def kucoin():
    s = j("https://api.kucoin.com/api/v2/symbols")["data"]
    usdt = [x for x in s if x.get("quoteCurrency") == "USDT"]
    k = j("https://api.kucoin.com/api/v1/market/candles", {"symbol": "BTC-USDT", "type": "1hour", "startAt": DAY0, "endAt": DAY0 + 3 * 3600})["data"]
    return f"{len(usdt)} USDT pairs; 1h 2025-06-01 00-03 UTC: {[dt.datetime.fromtimestamp(int(r[0]), dt.timezone.utc).strftime('%H:%M') for r in k]} close {k[0][2]}"
probe("kucoin spot (new)", kucoin)
def mexc():
    s = j("https://api.mexc.com/api/v3/exchangeInfo")["symbols"]
    usdt = [x for x in s if x.get("quoteAsset") == "USDT"]
    k = j("https://api.mexc.com/api/v3/klines", {"symbol": "BTCUSDT", "interval": "60m", "startTime": DAY0 * 1000, "endTime": (DAY0 + 3 * 3600) * 1000, "limit": 1000})
    return f"{len(usdt)} USDT pairs; 1h 2025-06-01 00-03 UTC: {[dt.datetime.fromtimestamp(int(r[0]) / 1000, dt.timezone.utc).strftime('%H:%M') for r in k]} close {k[0][4]}"
probe("mexc spot (new)", mexc)
print("done", flush=True)
