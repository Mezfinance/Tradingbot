"""Probe for the Strategy 1 expansion run (s1_expand.sh): one call per data source the chain uses, printing OK/FAIL
and the shape the scripts expect. Run on the Fly helper (syd) before the full run; ~1 min, public endpoints only."""
import httpx, time, sys, datetime as dt
# --only a,b : re-probe just these xvenues names (skips the 14 original sources) and merge into cex/venues_ok.json
ONLY = sys.argv[sys.argv.index("--only") + 1].split(",") if "--only" in sys.argv else None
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
if ONLY: probe = lambda name, fn: None  # noqa: E731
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

# --- every expansion venue (xvenues.py): market list, a known pair's daily + hourly candles in June 2025, first-day
#     search, and for perp sources how many markets carry a launch time. Usable venues -> cex/venues_ok.json, which
#     s1_expand.sh reads. One line per venue: USABLE / NO (reason).
import json, os
import xvenues as X
os.makedirs("cex", exist_ok=True)
D0, D1 = DAY0, DAY0 + 10 * 86400
ok = []
for v in [v for v in X.ALL_VENUES if not ONLY or v.name in ONLY]:
    t = time.time()
    try:
        mk = v.markets()
        nq = sum(1 for m in mk if X.quote_ok(m.get("quote")))
        nl = sum(1 for m in mk if m.get("listed_ts"))
        d = v.candles(v.test_symbol, "1d", D0, D1)
        if v.name == "htx":
            h = v.candles(v.test_symbol, "1h", time.time() - 6 * 3600, time.time())
        elif v.name == "kraken":
            h = v.candles(v.test_symbol, "1h", D0, D0 + 2 * 3600)
        else:
            h = v.candles(v.test_symbol, "1h", D0, D0 + 6 * 3600)
        hbody = X.LAST_BODY.get(v.name, "")
        hrecent = len(v.candles(v.test_symbol, "1h", time.time() - 6 * 3600, time.time())) if len(h) < 2 else None
        fd = None if v.kind == "perp" or v.precise else v.first_day(v.test_symbol)
        if v.name == "kraken": fd = v.first_day(v.test_symbol)
        why = []
        if not mk: why.append("no market list")
        if v.kind == "spot" and not nq: why.append("no USD/USDT/KRW/EUR/... pairs")
        if v.kind == "perp" and not nl: why.append("no launch times")
        recent_only = len(h) < 2 and (hrecent or 0) >= 2   # like HTX: only recent listings get an hour (older -> day_only, skipped)
        if len(h) < 2 and not recent_only: why.append(f"hourly candles {len(h)}")
        if v.kind == "spot" and not v.precise and v.name != "htx" and (not fd or fd > X.START + 3 * 86400):
            why.append("first day " + (dt.datetime.fromtimestamp(fd, dt.timezone.utc).strftime("%Y-%m-%d") if fd else "missing")
                       + " for a pair trading before 2024 (history or paging wrong: would invent new listings)")
        if v.kind == "spot" and not v.precise and v.name != "htx" and len(d) < 5: why.append(f"daily candles {len(d)}")
        verdict = ("USABLE (hourly only recent)" if recent_only else "USABLE") if not why else "NO (" + "; ".join(why) + ")"
        if not why: ok.append(v.name)
        fds = dt.datetime.fromtimestamp(fd, dt.timezone.utc).strftime("%Y-%m-%d") if fd else "-"
        print(f"{verdict:8} {v.name:17} {v.kind:4} markets {len(mk):>5} quote-ok {nq:>5} launch-times {nl:>5} | {v.test_symbol}: "
              f"1d {len(d):>3}  1h {len(h):>3}  first day {fds}  ({time.time() - t:.0f}s)"
              + (f"  last error: {X.LAST_ERROR[v.name]}" if why and v.name in X.LAST_ERROR else ""), flush=True)
        if why and v.name in X.LAST_BODY: print(f"         last response: {X.LAST_BODY[v.name]}", flush=True)
        if hrecent is not None: print(f"         hourly June 2025 response: {hbody}\n         hourly candles in the last 6 h: {hrecent}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"NO       {v.name:17} crashed: {type(e).__name__}: {str(e)[:200]}", flush=True)
if ONLY and os.path.exists("cex/venues_ok.json"):
    keep = [n for n in json.load(open("cex/venues_ok.json")) if n not in ONLY]
    ok = [v.name for v in X.ALL_VENUES if v.name in set(keep) | set(ok)]
json.dump(ok, open("cex/venues_ok.json", "w"))
print(f"usable venues ({len(ok)}): {','.join(ok)}", flush=True)
print("not trackable:", "; ".join(f"{k} ({v})" for k, v in X.NOT_TRACKABLE.items()), flush=True)
print("done", flush=True)
