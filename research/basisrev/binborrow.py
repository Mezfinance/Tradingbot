"""Binance cross-margin borrow check for the basisrev short-spot coins (READ ONLY, Jerome's own key, run on his Mac).

The basisrev edge (12-08) is Binance spot trading 5%+ above the perps on negative-funding coins: sell Binance spot
into the spike, go long a perp on Bybit / Gate / MEXC / OKX, close when the gap closes. Selling spot you don't hold
needs Binance margin borrow. This script reads, per coin:
  - margin asset listed / borrowable flag (allAssets)
  - your VIP level's daily rate + account borrow limit (crossMarginData)
  - what YOUR account can borrow right now (maxBorrowable: depends on your collateral, 0 with an empty margin wallet)
  - Binance's platform-wide lendable inventory (available-inventory): the pool everyone borrows from
  - next hourly rate, and 30 days of daily rate history (interestRateHistory)
and writes them to a JSON file that verify.py takes as --borrow-file (rate at each trade's entry day).

Key: a READ-ONLY Binance API key (only "Enable Reading" ticked). Never pass it on the command line; put it in the
environment from a silent prompt:
    read -rs BINANCE_KEY && read -rs BINANCE_SECRET && export BINANCE_KEY BINANCE_SECRET
    python research/basisrev/binborrow.py [--assets EUL,VANA,...] [--out ~/binborrow.json]
Places no orders and never borrows. Stdlib only (Python 3.9+).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HOST = "https://api.binance.com"
DEFAULT = "EUL,VANA,MEME,BIGTIME,THE,MOVE,ERA,BERA,ACE,BLUR,EVAA,QNT,ONDO"
_OFF = [0]


def call(path, params=None, signed=True, key="", secret=""):
    """-> (data or None, error text)."""
    q = dict(params or {})
    if signed:
        q["timestamp"] = int(time.time() * 1000) + _OFF[0]
        q["recvWindow"] = 10000
    qs = urllib.parse.urlencode(q)
    if signed:
        qs += "&signature=" + hmac.new(secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
    req = urllib.request.Request(f"{HOST}{path}?{qs}", headers={"X-MBX-APIKEY": key} if key else {})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode()), ""
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode()[:200]
        except Exception:  # noqa: BLE001
            body = ""
        return None, f"HTTP {e.code} {body}"
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__} (details hidden: they can echo the key)"


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--assets", default=DEFAULT)
    ap.add_argument("--days", type=int, default=30, help="daily rate history window (Binance serves up to ~30 d per call)")
    ap.add_argument("--out", default=os.path.expanduser("~/binborrow.json"))
    a = ap.parse_args()
    # pasted keys can carry invisible characters (e.g. U+2028 line separator): Binance keys are alphanumeric only
    key = re.sub(r"[^A-Za-z0-9]", "", os.environ.get("BINANCE_KEY", ""))
    secret = re.sub(r"[^A-Za-z0-9]", "", os.environ.get("BINANCE_SECRET", ""))
    if not key or not secret:
        sys.exit("set BINANCE_KEY and BINANCE_SECRET in the environment first (read -rs ...), never on the command line")
    st, err = call("/api/v3/time", signed=False)
    ok, err = call("/sapi/v1/margin/allAssets", signed=False, key=key)
    if not ok:
        sys.exit(f"key check failed: {err}. Nothing else was called.")
    if st:
        _OFF[0] = int(st["serverTime"]) - int(time.time() * 1000)
    assets = [x.strip().upper() for x in a.assets.split(",") if x.strip()]

    allx, err = call("/sapi/v1/margin/allAssets", signed=False, key=key)
    listed = {x.get("assetName"): x for x in allx or [] if isinstance(x, dict)}
    print(f"margin assets listed: {len(listed)} {err}")
    inv, err = call("/sapi/v1/margin/available-inventory", {"type": "MARGIN"}, key=key, secret=secret)
    pool = (inv or {}).get("assets") or {}
    print(f"platform inventory: {len(pool)} assets {err}")
    nh, err = call("/sapi/v1/margin/next-hourly-interest-rate", {"assets": ",".join(assets), "isIsolated": "FALSE"},
                   key=key, secret=secret)
    nexth = {x.get("asset"): fnum(x.get("nextHourlyInterestRate")) for x in nh or [] if isinstance(x, dict)}
    if err:
        print(f"next-hourly-interest-rate: {err}")

    px, _ = call("/api/v3/ticker/price", signed=False)
    price = {x["symbol"]: fnum(x["price"]) for x in px or [] if isinstance(x, dict)}
    out = {}
    t1 = int(time.time() * 1000)
    print(f"\n{'coin':8s} {'listed':6s} {'brw':4s} {'vip':3s} {'rate/d':>8s} {'next/d':>8s} {'30d med':>8s} {'30d max':>8s} "
          f"{'acct now':>12s} {'acct limit':>12s} {'pool':>14s} {'pool $':>12s}  notes")
    for c in assets:
        notes = []
        la = listed.get(c) or {}
        cm, e1 = call("/sapi/v1/margin/crossMarginData", {"coin": c}, key=key, secret=secret)
        cm = (cm or [{}])[0] if isinstance(cm, list) and cm else {}
        mb, e2 = call("/sapi/v1/margin/maxBorrowable", {"asset": c}, key=key, secret=secret)
        hist = []
        start = t1 - a.days * 86400_000
        h, e3 = call("/sapi/v1/margin/interestRateHistory", {"asset": c, "startTime": start, "endTime": t1},
                     key=key, secret=secret)
        for x in h or []:
            if isinstance(x, dict) and fnum(x.get("dailyInterestRate")) is not None:
                hist.append([int(x["timestamp"]), fnum(x["dailyInterestRate"])])
        hist.sort()
        for e in (e1, e2, e3):
            if e:
                notes.append(e[:80])
        rates = sorted(r for _, r in hist)
        med = rates[len(rates) // 2] if rates else None
        mx = rates[-1] if rates else None
        nxt = nexth.get(c)
        p = price.get(c + "USDT")
        pl = fnum(pool.get(c))
        rec = {"listed": bool(la), "borrowable": la.get("isBorrowable", cm.get("borrowable")),
               "vip": cm.get("vipLevel"), "daily_now": fnum(cm.get("dailyInterest")),
               "next_daily": nxt * 24 if nxt is not None else None, "hist": hist,
               "acct_amount": fnum((mb or {}).get("amount")), "acct_limit": fnum((mb or {}).get("borrowLimit") or cm.get("borrowLimit")),
               "pool": pl, "price": p}
        out[c] = rec

        def pct(x):
            return f"{x * 100:7.3f}%" if x is not None else f"{'-':>8s}"

        def amt(x):
            return f"{x:12,.1f}" if x is not None else f"{'-':>12s}"
        print(f"{c:8s} {'yes' if rec['listed'] else 'NO':6s} {str(rec['borrowable'])[:4]:4s} {str(rec['vip'] or '-'):3s} "
              f"{pct(rec['daily_now'])} {pct(rec['next_daily'])} {pct(med)} {pct(mx)} {amt(rec['acct_amount'])} "
              f"{amt(rec['acct_limit'])} {amt(pl):>14s} {(f'{pl * p:12,.0f}' if pl and p else f'{chr(45):>12s}')}  "
              f"{'; '.join(notes)}", flush=True)
    with open(a.out, "w") as fh:
        json.dump({"ts": int(time.time()), "assets": out}, fh)
    print(f"\nrate/d = your VIP level's daily rate now; next/d = next hourly rate x 24; 30d med/max = daily history; "
          f"acct now = what this account can borrow now (needs collateral in the cross-margin wallet); "
          f"pool = Binance's lendable inventory for everyone.\nwrote {a.out}\nDONE")


if __name__ == "__main__":
    main()
