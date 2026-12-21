"""Shortbook deck: correlation of the backtest book to BTC and ETH (Jerome 12-20, hedge-fund deck).

Runs on the Mac (stdlib). Embedded = the 4-year expected-case (3/4 edge, 2x margin, $300k Bybit+Gate)
monthly returns from deck4y.json (before fees 'g', after fees approx 'n', %). Fetches Bybit spot monthly
closes for BTC, ETH and an equal-weight basket of 20 large alts (ALT20, current large caps: survivor-biased),
Yahoo monthly closes for the S&P 500 and Nasdaq 100 (12-20, Jerome: share markets too), and FRED rates
(fed funds, US 2y/10y, Germany/UK/Japan 10y; month-on-month change in percentage points, 'up' = rates rose), and prints correlation, beta, the book in up / down months and the
book in the 5 worst coin months. Writes ~/deck_btc.json (atomic) so a rerun is not needed to reread.

  python3 research/listings/deck_btc.py
  python3 research/listings/deck_btc.py --only rates   # rerun the FRED rate lines only, merged into ~/deck_btc.json
"""
import json, os, statistics as st, urllib.parse, urllib.request

LAB = ["2022-12", "2023-01", "2023-02", "2023-03", "2023-04", "2023-05", "2023-06", "2023-07", "2023-08", "2023-09", "2023-10", "2023-11", "2023-12", "2024-01", "2024-02", "2024-03", "2024-04", "2024-05", "2024-06", "2024-07", "2024-08", "2024-09", "2024-10", "2024-11", "2024-12", "2025-01", "2025-02", "2025-03", "2025-04", "2025-05", "2025-06", "2025-07", "2025-08", "2025-09", "2025-10", "2025-11", "2025-12", "2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12"]
G = [-0.3, 0.7, -0.7, 1.0, 1.0, 9.5, 0.9, 0.3, 5.9, -0.8, 0.8, -8.9, 0.3, 0.0, -2.8, -3.5, 2.9, 0.3, 5.7, 0.3, 1.5, -10.9, 1.3, -2.6, 13.0, 8.8, 19.8, 24.0, 5.5, 9.2, 5.4, -5.4, -3.3, 26.8, 21.0, 25.7, 3.5, 5.2, 1.9, 1.1, 4.6, 6.3, 5.2, 5.4, -1.6, 2.6, 12.6, 2.9, 2.3]
N = [-0.6, 0.4, -0.9, 0.8, 0.6, 5.5, 0.4, 0.0, 3.4, -1.1, 0.6, -9.2, 0.1, -0.3, -3.0, -3.7, 2.7, 0.1, 5.4, 0.0, 1.2, -11.1, 1.1, -2.8, 12.7, 8.6, 12.2, 14.2, 3.1, 5.3, 3.1, -5.6, -3.6, 19.9, 12.4, 15.2, 1.9, 3.0, 1.0, 0.5, 2.6, 3.6, 3.0, 3.1, -1.8, 2.1, 7.4, 1.6, 1.2]


UA = {"User-Agent": "Mozilla/5.0"}
ALTS = ["ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT", "ADAUSDT", "TRXUSDT", "AVAXUSDT", "LINKUSDT", "DOTUSDT",
        "LTCUSDT", "BCHUSDT", "XLMUSDT", "UNIUSDT", "ATOMUSDT", "NEARUSDT", "ETCUSDT", "FILUSDT", "APTUSDT", "HBARUSDT"]


def get(u):
    return json.load(urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=20))


def pct(closes):
    import datetime as dt
    out, prev = {}, None
    for t, c in sorted(closes):
        lab = dt.datetime.utcfromtimestamp(t).strftime("%Y-%m")
        if prev:
            out[lab] = (c / prev - 1) * 100
        prev = c
    return out


def monthly(sym):
    u = f"https://api.bybit.com/v5/market/kline?category=spot&symbol={sym}&interval=M&limit=60"
    rows = get(u)["result"]["list"]
    return pct([(int(r[0]) / 1000, float(r[4])) for r in rows])


def yahoo(sym):
    q = urllib.parse.quote(sym)
    r = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{q}?interval=1mo&range=5y")["chart"]["result"][0]
    cl = r["indicators"]["quote"][0]["close"]
    rows = [(t + 86400 * 5, c) for t, c in zip(r["timestamp"], cl) if c]  # month-start stamps can sit a day early in UTC
    seen = {}
    for t, c in rows:
        import datetime as dt
        seen[dt.datetime.utcfromtimestamp(t).strftime("%Y-%m")] = (t, c)  # last row of a month = latest close
    return pct(list(seen.values()))


def fred(sid):
    """Monthly change in a FRED rate series, percentage points (12-20, Jerome: US and global rates)."""
    import csv, io
    u = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd=2022-06-01"
    import time
    for i in range(4):  # FRED can be slow: 90 s timeout, 4 tries (12-20 fed funds timed out at 30 s)
        try:
            txt = urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=90).read().decode()
            break
        except Exception as e:
            print(f"  {sid} try {i + 1} failed: {e}", flush=True)
            if i == 3:
                raise
            time.sleep(5 * (i + 1))
    lv = {}
    for row in csv.reader(io.StringIO(txt)):
        if len(row) < 2 or not row[0][:4].isdigit() or row[1] in ("", "."):
            continue
        lv[row[0][:7]] = float(row[1])  # daily series: last value of the month
    ks = sorted(lv)
    return {k: lv[k] - lv[p] for p, k in zip(ks, ks[1:])}


def alt_index():
    per = {}
    for s in ALTS:
        try:
            per[s] = monthly(s)
        except Exception as e:
            print("skip", s, e)
    labs = sorted({k for m in per.values() for k in m})
    return {k: st.mean([m[k] for m in per.values() if k in m]) for k in labs if sum(k in m for m in per.values()) >= 5}


def corr(a, b):
    ma, mb = st.mean(a), st.mean(b)
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (len(a) - 1)
    return cov / (st.stdev(a) * st.stdev(b)), cov / st.variance(b)


import sys
p = os.path.expanduser("~/deck_btc.json")
res = {}
ONLY = sys.argv[sys.argv.index("--only") + 1] if "--only" in sys.argv else ""  # e.g. --only rates
if ONLY and os.path.exists(p):
    res = json.load(open(p))  # keep the earlier series, replace only the rerun ones
SERIES = [("BTC", lambda: monthly("BTCUSDT")), ("ETH", lambda: monthly("ETHUSDT")),
          ("ALT20 equal-weight", alt_index), ("S&P 500", lambda: yahoo("^GSPC")), ("Nasdaq 100", lambda: yahoo("^NDX")),
          ("US fed funds (chg pp)", lambda: fred("FEDFUNDS")), ("US 2y yield (chg pp)", lambda: fred("DGS2")),
          ("US 10y yield (chg pp)", lambda: fred("DGS10")), ("Germany 10y (chg pp)", lambda: fred("IRLTLT01DEM156N")),
          ("UK 10y (chg pp)", lambda: fred("IRLTLT01GBM156N")), ("Japan 10y (chg pp)", lambda: fred("IRLTLT01JPM156N"))]
for name, fn in SERIES:
    if ONLY == "rates" and "(chg pp)" not in name:
        continue
    try:
        m = fn()
    except Exception as e:
        print(name, "FAILED", e)
        continue
    keys = [k for k in LAB if k in m]
    for tag, R in (("gross", G), ("net", N)):
        book = [R[LAB.index(k)] for k in keys]
        coin = [m[k] for k in keys]
        c, beta = corr(book, coin)
        up = [b for b, x in zip(book, coin) if x > 0]
        dn = [b for b, x in zip(book, coin) if x <= 0]
        worst = sorted(zip(coin, book, keys))[:5]
        r = dict(months=len(keys), corr=round(c, 2), beta=round(beta, 2),
                 up_months=len(up), book_mean_up=round(st.mean(up), 2) if up else None,
                 down_months=len(dn), book_mean_down=round(st.mean(dn), 2) if dn else None,
                 book_pos_in_down=round(100 * sum(b > 0 for b in dn) / len(dn)) if dn else None,
                 worst_months=[(k, round(x, 1), round(b, 1)) for x, b, k in worst])
        res[f"{name} {tag}"] = r
        print(name, tag, json.dumps(r))
    res[f"{name} monthly"] = {k: round(m[k], 2) for k in keys}
with open(p + ".tmp", "w") as f:
    json.dump(res, f)
os.replace(p + ".tmp", p)
print("wrote", p)
