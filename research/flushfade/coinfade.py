"""One coin's 15 min fade after each Bitget funding settlement, straight from Bitget's public API (12-10, Jerome:
what has AAPL done after funding <= -0.5%? The recorder and the 90 d backtest only hold coins with >= $2M 24 h
turnover when they were built, so a thin or newly listed contract can be missing from both).

  python3 coinfade.py AAPL                # finds every Bitget USDT perp whose symbol contains AAPL
  python3 coinfade.py AAPL --thr 0.5 --hold 15

Prints: matching contracts with 24 h turnover and the current funding rate; every settlement in Bitget's funding
history (rate, interval); and for each settlement with |f| >= --thr the FADE (short after negative funding, long after
positive) from the open of the first 1m bar after T to the open of the bar --hold minutes later, minus 2 taker fees
(0.06% each). Bar opens = optimistic fills (the live book fills ~1-3 s after T). Read-only, stdlib, Python 3.8+.
"""
import argparse
import json
import statistics
import sys
import time
import urllib.request

B = "https://api.bitget.com"
PT = "usdt-futures"
FEE = 0.0006


def get(path):
    req = urllib.request.Request(B + path, headers={"User-Agent": "mzfq-coinfade"})
    for i in range(4):
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.loads(r.read().decode())
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(1 + i)
    print(f"  ! {path[:80]}: {err}")
    return {}


def f_(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("coin")
    ap.add_argument("--thr", type=float, default=0.5, help="|f| in %% to trade (default 0.5)")
    ap.add_argument("--hold", type=int, default=15, help="minutes")
    a = ap.parse_args(argv)
    c = a.coin.upper()
    tk = (get(f"/api/v2/mix/market/tickers?productType={PT}") or {}).get("data") or []
    syms = [t for t in tk if c in t.get("symbol", "")]
    if not syms:
        print(f"no Bitget USDT perp contains {c}")
        return 1
    print("contracts:")
    for t in syms:
        print(f"  {t['symbol']:<14} 24h turnover ${f_(t.get('usdtVolume') or t.get('quoteVolume')):>14,.0f}  "
              f"funding now {f_(t.get('fundingRate')) * 100:+.4f}%  last {t.get('lastPr')}")
    all_tr = []
    for t in syms:
        s = t["symbol"]
        hist, page = [], 1
        while page <= 20:
            d = (get(f"/api/v2/mix/market/history-fund-rate?symbol={s}&productType={PT}&pageSize=100&pageNo={page}")
                 or {}).get("data") or []
            if not d:
                break
            hist += [(int(f_(r["fundingTime"])) // 1000, f_(r["fundingRate"])) for r in d]
            if len(d) < 100:
                break
            page += 1
        hist = sorted(set(hist))
        print(f"\n{s}: {len(hist)} settlements in Bitget history"
              + (f" ({time.strftime('%Y-%m-%d', time.gmtime(hist[0][0]))} .. "
                 f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(hist[-1][0]))} UTC)" if hist else ""))
        if hist:
            fs = [f for _, f in hist]
            print(f"  funding: min {min(fs) * 100:+.4f}%  median {statistics.median(fs) * 100:+.4f}%  "
                  f"max {max(fs) * 100:+.4f}%  |f| >= {a.thr}%: {sum(abs(f) * 100 >= a.thr for f in fs)}")
        print(f"  {'settlement UTC':<17} {'iv':>4} {'f %':>9}  side   {'in':>10} {'out':>10}  net %")
        prev = None
        for T, f in hist:
            iv = (T - prev) / 3600 if prev else 0
            prev = T
            if abs(f) * 100 < a.thr:
                continue
            side = -1 if f < 0 else 1           # fade: short after negative funding, long after positive
            st = T * 1000
            k = (get(f"/api/v2/mix/market/history-candles?symbol={s}&productType={PT}&granularity=1m"
                     f"&startTime={st}&endTime={st + (a.hold + 2) * 60000}&limit=200") or {}).get("data") or []
            bars = sorted((int(f_(r[0])) // 1000, f_(r[1])) for r in k)
            bars = [b for b in bars if b[0] >= T]
            if len(bars) < a.hold + 1 or bars[0][0] - T > 60:
                print(f"  {time.strftime('%m-%d %H:%M', time.gmtime(T)):<17} {iv:>4.0f} {f * 100:>+9.4f}  "
                      f"{'short' if side < 0 else 'long':<5}  no 1m bars")
                continue
            p_in, p_out = bars[0][1], bars[a.hold][1]
            net = side * (p_out / p_in - 1) - 2 * FEE
            all_tr.append((side, net))
            print(f"  {time.strftime('%Y-%m-%d %H:%M', time.gmtime(T)):<17} {iv:>4.0f} {f * 100:>+9.4f}  "
                  f"{'short' if side < 0 else 'long':<5}  {p_in:>10.4f} {p_out:>10.4f}  {net * 100:+.2f}")
            time.sleep(0.12)
    for name, sel in (("all", lambda x: True), ("shorts (f < 0)", lambda x: x[0] < 0), ("longs (f > 0)", lambda x: x[0] > 0)):
        xs = [n for sd, n in all_tr if sel((sd, n))]
        if xs:
            print(f"\n{name}: n {len(xs)}  mean {statistics.mean(xs) * 100:+.2f}%  median "
                  f"{statistics.median(xs) * 100:+.2f}%  win {sum(x > 0 for x in xs) / len(xs):.0%}  "
                  f"$ at $1k {sum(xs) * 1000:+.0f}")
    if not all_tr:
        print(f"\nno settlement with |f| >= {a.thr}% had 1m bars")
    return 0


if __name__ == "__main__":
    sys.exit(main())
