"""Shortbook deck: correlation of the backtest book to BTC and ETH (Jerome 12-20, hedge-fund deck).

Runs on the Mac (stdlib). Embedded = the 4-year expected-case (3/4 edge, 2x margin, $300k Bybit+Gate)
monthly returns from deck4y.json (before fees 'g', after fees approx 'n', %). Fetches Bybit spot monthly
closes for BTCUSDT / ETHUSDT and prints correlation, beta, the book in up / down months and the
book in the 5 worst coin months. Writes ~/deck_btc.json (atomic) so a rerun is not needed to reread.

  python3 research/listings/deck_btc.py
"""
import json, os, statistics as st, urllib.request

LAB = ["2022-12", "2023-01", "2023-02", "2023-03", "2023-04", "2023-05", "2023-06", "2023-07", "2023-08", "2023-09", "2023-10", "2023-11", "2023-12", "2024-01", "2024-02", "2024-03", "2024-04", "2024-05", "2024-06", "2024-07", "2024-08", "2024-09", "2024-10", "2024-11", "2024-12", "2025-01", "2025-02", "2025-03", "2025-04", "2025-05", "2025-06", "2025-07", "2025-08", "2025-09", "2025-10", "2025-11", "2025-12", "2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12"]
G = [-0.3, 0.7, -0.7, 1.0, 1.0, 9.5, 0.9, 0.3, 5.9, -0.8, 0.8, -8.9, 0.3, 0.0, -2.8, -3.5, 2.9, 0.3, 5.7, 0.3, 1.5, -10.9, 1.3, -2.6, 13.0, 8.8, 19.8, 24.0, 5.5, 9.2, 5.4, -5.4, -3.3, 26.8, 21.0, 25.7, 3.5, 5.2, 1.9, 1.1, 4.6, 6.3, 5.2, 5.4, -1.6, 2.6, 12.6, 2.9, 2.3]
N = [-0.6, 0.4, -0.9, 0.8, 0.6, 5.5, 0.4, 0.0, 3.4, -1.1, 0.6, -9.2, 0.1, -0.3, -3.0, -3.7, 2.7, 0.1, 5.4, 0.0, 1.2, -11.1, 1.1, -2.8, 12.7, 8.6, 12.2, 14.2, 3.1, 5.3, 3.1, -5.6, -3.6, 19.9, 12.4, 15.2, 1.9, 3.0, 1.0, 0.5, 2.6, 3.6, 3.0, 3.1, -1.8, 2.1, 7.4, 1.6, 1.2]


def monthly(sym):
    u = f"https://api.bybit.com/v5/market/kline?category=spot&symbol={sym}&interval=M&limit=60"
    rows = json.load(urllib.request.urlopen(u, timeout=20))["result"]["list"]
    rows.sort(key=lambda r: int(r[0]))
    import datetime as dt
    out, prev = {}, None
    for r in rows:
        lab = dt.datetime.utcfromtimestamp(int(r[0]) / 1000).strftime("%Y-%m")
        c = float(r[4])
        if prev:
            out[lab] = (c / prev - 1) * 100
        prev = c
    return out


def corr(a, b):
    ma, mb = st.mean(a), st.mean(b)
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (len(a) - 1)
    return cov / (st.stdev(a) * st.stdev(b)), cov / st.variance(b)


res = {}
for sym in ("BTCUSDT", "ETHUSDT"):
    m = monthly(sym)
    keys = [k for k in LAB if k in m]
    for tag, R in (("gross", G), ("net", N)):
        book = [R[LAB.index(k)] for k in keys]
        coin = [m[k] for k in keys]
        c, beta = corr(book, coin)
        up = [b for b, x in zip(book, coin) if x > 0]
        dn = [b for b, x in zip(book, coin) if x <= 0]
        worst = sorted(zip(coin, book, keys))[:5]
        r = dict(months=len(keys), corr=round(c, 2), beta=round(beta, 2),
                 coin_up_months=len(up), book_mean_coin_up=round(st.mean(up), 2),
                 coin_down_months=len(dn), book_mean_coin_down=round(st.mean(dn), 2),
                 book_pos_in_coin_down=round(100 * sum(b > 0 for b in dn) / len(dn)),
                 worst_coin_months=[(k, round(x, 1), round(b, 1)) for x, b, k in worst])
        res[f"{sym} {tag}"] = r
        print(sym, tag, json.dumps(r))
    res[f"{sym} monthly"] = {k: round(m[k], 2) for k in keys}
p = os.path.expanduser("~/deck_btc.json")
with open(p + ".tmp", "w") as f:
    json.dump(res, f)
os.replace(p + ".tmp", p)
print("wrote", p)
