"""BTC grid backtest, step 1: hourly BTCUSDT prices and BTC perp funding history. Public endpoints, read only.
Run on Fly (the sandbox can't reach the exchanges). Writes to OUT (default /data/btcgrid):
  btc_1h.csv           Binance spot BTCUSDT 1h klines since 2017-08-17 (ts,open,high,low,close)
  funding_<venue>.csv  bybit (BTCUSDT, 2020-03+), binance (BTCUSDT, 2019-09+), bitmex (XBTUSD, 2016+)
  funding.csv          one rate per 8 h: Bybit where it has a print, else Binance, else BitMEX (BitMEX settled at
                       04/12/20 UTC; its prints are moved to the 00/08/16 slot before them)
and prints the monthly mean funding (annualised) per venue.
Usage: python fetch.py [OUT]"""
import calendar, csv, json, os, sys, time, urllib.request
from urllib.parse import urlencode

OUT = sys.argv[1] if len(sys.argv) > 1 else "/data/btcgrid"
os.makedirs(OUT, exist_ok=True)
NOW = int(time.time())
LAST = {}


def get(url, params, pace):
    host = url.split("/")[2]
    for a in range(6):
        w = LAST.get(host, 0) + pace - time.time()
        if w > 0:
            time.sleep(w)
        LAST[host] = time.time()
        try:
            req = urllib.request.Request(url + "?" + urlencode(params), headers={"User-Agent": "btcgrid/0.1"})
            return json.load(urllib.request.urlopen(req, timeout=30))
        except urllib.error.HTTPError as e:
            print("http", e.code, url, params, flush=True)
            if e.code in (418, 429) or e.code >= 500:
                time.sleep(min(90, 5 * 2 ** a))
                continue
            return None
        except Exception as e:
            print("err", e, url, flush=True)
            time.sleep(3 * 2 ** a)
    return None


def klines():
    path = os.path.join(OUT, "btc_1h.csv")
    rows, t = [], 1502928000 * 1000
    while t < NOW * 1000:
        d = get("https://api.binance.com/api/v3/klines", dict(symbol="BTCUSDT", interval="1h", startTime=t, limit=1000), 0.3)
        if not d:
            break
        for k in d:
            rows.append((k[0] // 1000, k[1], k[2], k[3], k[4]))
        t = d[-1][0] + 3600 * 1000
        if len(d) < 1000:
            break
    with open(path, "w") as f:
        w = csv.writer(f)
        w.writerow(["ts", "open", "high", "low", "close"])
        w.writerows(rows)
    print(f"klines: {len(rows)} hours to {path}", flush=True)


def slot(t):
    return t - t % 28800


def binance():
    out, t = {}, 1567900800 * 1000
    while True:
        d = get("https://fapi.binance.com/fapi/v1/fundingRate", dict(symbol="BTCUSDT", startTime=t, limit=1000), 0.5)
        if not d:
            break
        for r in d:
            ts = int(r["fundingTime"]) // 1000
            out[slot(ts + 60)] = float(r["fundingRate"])
        t = int(d[-1]["fundingTime"]) + 1
        if len(d) < 1000:
            break
    return out


def bybit():
    out, end = {}, NOW * 1000
    while True:
        d = get("https://api.bybit.com/v5/market/funding/history",
                dict(category="linear", symbol="BTCUSDT", endTime=end, limit=200), 0.3)
        lst = ((d or {}).get("result") or {}).get("list") or []
        if not lst:
            break
        for r in lst:
            ts = int(r["fundingRateTimestamp"]) // 1000
            out[slot(ts + 60)] = float(r["fundingRate"])
        end = min(int(r["fundingRateTimestamp"]) for r in lst) - 1
        if len(lst) < 200:
            break
    return out


def bitmex():
    out, start = {}, 0
    while True:
        d = get("https://www.bitmex.com/api/v1/funding",
                dict(symbol="XBTUSD", count=500, start=start, reverse="false"), 2.2)
        if not d:
            break
        for r in d:
            ts = calendar.timegm(time.strptime(r["timestamp"][:19], "%Y-%m-%dT%H:%M:%S"))
            out[slot(ts - 4 * 3600 + 60)] = float(r["fundingRate"])
        start += len(d)
        if len(d) < 500:
            break
    return out


def save(name, d):
    with open(os.path.join(OUT, f"funding_{name}.csv"), "w") as f:
        w = csv.writer(f)
        w.writerow(["ts", "rate"])
        for k in sorted(d):
            w.writerow([k, d[k]])
    print(f"funding {name}: {len(d)} prints" + (f" {time.strftime('%Y-%m-%d', time.gmtime(min(d)))} .. "
                                                f"{time.strftime('%Y-%m-%d', time.gmtime(max(d)))}" if d else ""), flush=True)


def main():
    klines()
    v = {}
    for name, fn in (("bybit", bybit), ("binance", binance), ("bitmex", bitmex)):
        v[name] = fn()
        save(name, v[name])
    merged = {}
    for name in ("bitmex", "binance", "bybit"):
        merged.update(v[name])
    save("merged", merged)
    os.replace(os.path.join(OUT, "funding_merged.csv"), os.path.join(OUT, "funding.csv"))
    months = sorted({time.strftime("%Y-%m", time.gmtime(k)) for k in merged})
    print("\nmonthly mean funding, annualised (% per year on notional; long pays when positive)")
    print("month    " + "".join(f"{n:>9}" for n in ("bybit", "binance", "bitmex", "used")))
    for m in months:
        line = f"{m}  "
        for d in (v["bybit"], v["binance"], v["bitmex"], merged):
            xs = [r for k, r in d.items() if time.strftime("%Y-%m", time.gmtime(k)) == m]
            line += f"{sum(xs) / len(xs) * 3 * 365 * 100:9.1f}" if xs else f"{'':>9}"
        print(line)


if __name__ == "__main__":
    main()
