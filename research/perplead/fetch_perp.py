"""Perp trade tapes for the perp-lead study, from the exchanges' public daily archives. Read only, stdlib only.

    python3 research/perplead/fetch_perp.py --universe universe.json --coins WIF,POPCAT \
        --start 2026-12-02T00:00 --hours 6 --outdir perp

Binance USD-M aggTrades (data.binance.vision, ms timestamps) and Bybit linear trades (public.bybit.com, sub-ms
timestamps), cut to the window +-5 min, plus Binance spot SOLUSDT 1 s closes (prices SOL-quoted pools in USD). One file per
(venue, symbol): <outdir>/<venue>-<SYMBOL>.csv.gz with rows  t_ms,price,qty,side  (side = +1 taker buy,
-1 taker sell). Prices are per contract unit: a 1000BONK price is for 1000 BONK (the study rescales).
Hyperliquid has no free trade archive, so it is left out of the historical test.
"""
import argparse
import calendar
import csv
import gzip
import io
import json
import os
import sys
import time
import urllib.request
import zipfile

PAD_S = 300


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "research/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.read()
    except Exception as exc:  # noqa: BLE001
        print(f"  ! {url}: {exc}", file=sys.stderr)
        return None


def days(gte, lt):
    d = gte - gte % 86400
    while d < lt:
        yield time.strftime("%Y-%m-%d", time.gmtime(d))
        d += 86400


def binance(sym, gte, lt, out):
    n = 0
    for day in days(gte, lt):
        raw = fetch(f"https://data.binance.vision/data/futures/um/daily/aggTrades/{sym}/{sym}-aggTrades-{day}.zip")
        if not raw:
            continue
        z = zipfile.ZipFile(io.BytesIO(raw))
        with z.open(z.namelist()[0]) as f:
            for row in csv.reader(io.TextIOWrapper(f)):
                if not row or not row[0].isdigit():
                    continue  # header
                t = int(row[5])
                if t < gte * 1000 or t >= lt * 1000:
                    continue
                side = -1 if row[6].strip().lower() == "true" else 1  # buyer is maker = taker sold
                out.write(f"{t},{row[1]},{row[2]},{side}\n")
                n += 1
    return n


def sol_1s(sym, gte, lt, out):
    """SOL/USD at 1 s from Binance spot 1 s klines (close price as a qty-0 'trade'): only prices SOL pools in USD."""
    n = 0
    for day in days(gte, lt):
        raw = fetch(f"https://data.binance.vision/data/spot/daily/klines/{sym}/1s/{sym}-1s-{day}.zip")
        if not raw:
            continue
        z = zipfile.ZipFile(io.BytesIO(raw))
        with z.open(z.namelist()[0]) as f:
            for row in csv.reader(io.TextIOWrapper(f)):
                if not row or not row[0].isdigit():
                    continue
                t = int(row[0])
                t = t // 1000 if t > 1e14 else t  # spot archives moved to microseconds in 2025
                if gte * 1000 <= t < lt * 1000:
                    out.write(f"{t + 999},{row[4]},0,0\n")  # close of the second
                    n += 1
    return n


def bybit(sym, gte, lt, out):
    n = 0
    for day in days(gte, lt):
        raw = fetch(f"https://public.bybit.com/trading/{sym}/{sym}{day}.csv.gz")
        if not raw:
            continue
        rows = []
        for row in csv.reader(io.TextIOWrapper(gzip.GzipFile(fileobj=io.BytesIO(raw)))):
            if not row or row[0] == "timestamp":
                continue
            t = int(round(float(row[0]) * 1000))
            if t < gte * 1000 or t >= lt * 1000:
                continue
            rows.append((t, row[4], row[3], 1 if row[2] == "Buy" else -1))
        rows.sort(key=lambda r: r[0])  # the archive is newest first
        for t, p, q, s in rows:
            out.write(f"{t},{p},{q},{s}\n")
        n += len(rows)
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--universe", default="universe.json")
    ap.add_argument("--coins", required=True)
    ap.add_argument("--start", required=True, help="UTC, e.g. 2026-12-02T00:00")
    ap.add_argument("--hours", type=float, default=6)
    ap.add_argument("--outdir", default="perp")
    a = ap.parse_args()
    uni = json.load(open(a.universe))["coins"]
    gte = calendar.timegm(time.strptime(a.start, "%Y-%m-%dT%H:%M")) - PAD_S
    lt = int(gte + PAD_S + a.hours * 3600 + PAD_S)
    os.makedirs(a.outdir, exist_ok=True)
    jobs = [("binance", "SOLUSDT")]
    for coin in a.coins.split(","):
        for venue in ("binance", "bybit"):
            p = uni[coin]["perps"].get(venue)
            if p:
                jobs.append((venue, p["symbol"]))
    for venue, sym in jobs:
        path = os.path.join(a.outdir, f"{venue}-{sym}.csv.gz")
        if os.path.exists(path):
            print(f"{venue} {sym}: have it")
            continue
        with gzip.open(path + ".part", "wt") as out:
            n = (sol_1s if sym == "SOLUSDT" else binance if venue == "binance" else bybit)(sym, gte, lt, out)
        if not n:
            os.remove(path + ".part")
            print(f"{venue} {sym}: NO TRADES (archive missing or not published yet)", flush=True)
            continue
        os.replace(path + ".part", path)
        print(f"{venue} {sym}: {n} rows -> {path}", flush=True)


if __name__ == "__main__":
    main()
