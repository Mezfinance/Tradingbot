"""Backfill Gate 1m bars older than the API's 10,000-point limit from Gate's public monthly archive (read only).

Gate's REST API serves only the last 10,000 1m candles (~6.9 days), so fetch.py left the first ~7 days of the
14-day window empty on every gate_spot / gate_perp market. Gate publishes monthly files:
  https://download.gatedata.org/{biz}/{type}/{YYYYMM}/{MARKET}-{YYYYMM}.csv.gz
  biz spot | futures_usdt, type candlesticks_1m (also _5m, _1h, ...)
  spot columns:    timestamp, volume, close, high, low, open
  futures columns: timestamp, size, close, high, low, open
Gate publishes no spot 1m candles (probe 12-08: candlesticks_1m 404 for spot, 1h only), so spot minutes are built
from the month's trade file (spot/deals: timestamp, dealid, price, amount, side; streamed): close = last trade
price in the minute, USD volume = sum(amount x price). Perp minutes come from futures_usdt/candlesticks_1m.
A month's file appears after the month ends, so the current month stays on the API bars (there can be a gap of
a few hours between the archive's last month and the API's first minute; it is reported).

    python gatefill.py probe                  # archive reachable? 1m exists? which volume unit / timestamp convention
    python gatefill.py fill --dir /tmp/br     # fill empty minutes of every gate bars file (only empty minutes)

The probe compares the archive's 1h candles with the REST 1h candles (which go back far) for BTC_USDT spot and
perp: the volume column is matched to quote or base volume (spot) / contracts or USD (perp), and the timestamp to
the bar open or close. `fill` repeats that check itself and aborts if it can't decide. Stdlib only, no keys.
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "cexwash"))
from tapes import f, get  # noqa: E402

MIN = 60
URL = "https://download.gatedata.org/{biz}/{typ}/{ym}/{mk}-{ym}.csv.gz"
UA = {"User-Agent": "Mozilla/5.0 (research script)"}


def months(t0, t1):
    out, t = [], int(t0)
    while t <= t1:
        g = time.gmtime(t)
        ym = f"{g.tm_year}{g.tm_mon:02d}"
        if ym not in out:
            out.append(ym)
        t += 86400
    return out


def download(biz, typ, ym, mk, cache=None):
    """-> (status, rows [(ts, vol, close)]) ; status 'ok' / 'HTTP 404' / error text."""
    url = URL.format(biz=biz, typ=typ, ym=ym, mk=mk)
    cp = os.path.join(cache, f"{biz}_{typ}_{mk}_{ym}.csv.gz") if cache else None
    raw = None
    if cp and os.path.exists(cp):
        raw = open(cp, "rb").read()
    else:
        for i in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
                    raw = r.read()
                break
            except urllib.error.HTTPError as e:
                if e.code in (403, 404):
                    return f"HTTP {e.code}", []
                err = f"HTTP {e.code}"
            except Exception as e:  # noqa: BLE001
                err = repr(e)[:120]
            time.sleep(2 * (i + 1))
        if raw is None:
            return err, []
        if cp:
            os.makedirs(cache, exist_ok=True)
            with open(cp + ".tmp", "wb") as fh:
                fh.write(raw)
            os.replace(cp + ".tmp", cp)
    rows = []
    try:
        txt = gzip.GzipFile(fileobj=io.BytesIO(raw)).read().decode("utf-8", "replace")
    except OSError:
        txt = raw.decode("utf-8", "replace")
    for ln in txt.splitlines():
        p = ln.strip().split(",")
        if len(p) < 3:
            continue
        ts, vol, cl = f(p[0]), f(p[1]), f(p[2])
        if ts is None or cl is None:
            continue   # header
        if ts > 1e12:
            ts /= 1000
        rows.append((int(ts), vol or 0.0, cl))
    return "ok", rows


def deals_bars(mk, ym, t0, t1, peek=0):
    """Spot 1m bars built from Gate's monthly spot trade file (spot/deals; columns timestamp, dealid, price, amount,
    side), streamed so a big month never sits in memory. -> (status, rows [(minute_ts, quote_usd, close)]).
    close = price of the latest trade in the minute. peek=N returns the first N raw lines instead (probe)."""
    url = URL.format(biz="spot", typ="deals", ym=ym, mk=mk)
    last = {}
    for i in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
                gz = gzip.GzipFile(fileobj=r)
                out = []
                for k, raw in enumerate(io.TextIOWrapper(gz, encoding="utf-8", errors="replace")):
                    if peek:
                        out.append(raw.strip())
                        if len(out) >= peek:
                            return "ok", out
                        continue
                    p = raw.split(",")
                    if len(p) < 4:
                        continue
                    ts, px, amt = f(p[0]), f(p[2]), f(p[3])
                    if ts is None or not px:
                        continue
                    if ts > 1e12:
                        ts /= 1000
                    if not (t0 <= ts < t1):
                        continue
                    mn = int(ts // MIN * MIN)
                    q = abs(amt or 0.0) * px
                    o = last.get(mn)
                    if o is None:
                        last[mn] = [ts, px, q]
                    else:
                        o[2] += q
                        if ts >= o[0]:
                            o[0], o[1] = ts, px
                if peek:
                    return "ok", out
            return "ok", sorted((mn, v[2], v[1]) for mn, v in last.items())
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return f"HTTP {e.code}", []
            err = f"HTTP {e.code}"
        except Exception as e:  # noqa: BLE001
            err = repr(e)[:120]
        last = {}
        time.sleep(3 * (i + 1))
    return err, []


def rest_1h(spot, mk, a, b):
    """{ts: (close, quote_vol, base_vol_or_contracts)} from the REST 1h candles."""
    out = {}
    if spot:
        rows = get("https://api.gateio.ws/api/v4/spot/candlesticks",
                   {"currency_pair": mk, "interval": "1h", "from": a, "to": b}, tag="gate_spot") or []
        for r in rows if isinstance(rows, list) else []:
            out[int(r[0])] = (f(r[2]), f(r[1]), f(r[6]) if len(r) > 6 else None)
    else:
        rows = get("https://api.gateio.ws/api/v4/futures/usdt/candlesticks",
                   {"contract": mk, "interval": "1h", "from": a, "to": b}, tag="gate_perp") or []
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict):
                out[int(r["t"])] = (f(r.get("c")), f(r.get("sum")), f(r.get("v")))
    return out


def calibrate(spot, mk="BTC_USDT", verbose=True):
    """-> (shift_s, unit) or (None, reason). unit: spot 'quote'|'base'; perp 'contracts'|'usd'."""
    biz = "spot" if spot else "futures_usdt"
    g = time.gmtime(time.time() - 40 * 86400)   # a fully published month
    ym = f"{g.tm_year}{g.tm_mon:02d}"
    st, arch = download(biz, "candlesticks_1h", ym, mk)
    if verbose:
        print(f"  {biz} candlesticks_1h {ym} {mk}: {st}, {len(arch)} rows" + (f", first {arch[0]}" if arch else ""), flush=True)
    if not arch:
        return None, f"archive 1h {st}"
    ts = [t for t, _, _ in arch]
    rest = rest_1h(spot, mk, min(ts) + 86400, min(ts) + 86400 * 4)
    if not rest:
        return None, "REST 1h empty"
    best = None
    for shift in (0, 3600, -3600):
        hits = [(v, c, rest[t + shift]) for t, v, c in arch if (t + shift) in rest]
        if len(hits) < 24:
            continue
        cm = sum(1 for v, c, r in hits if r[0] and abs(c / r[0] - 1) < 1e-6) / len(hits)
        if best is None or cm > best[1]:
            best = (shift, cm, hits)
    if best is None or best[1] < 0.9:
        return None, f"closes don't line up (best match {best[1] if best else 0:.0%})"
    shift, cm, hits = best
    import statistics
    rq = [v / r[1] for v, c, r in hits if r[1]]
    rb = [v / r[2] for v, c, r in hits if r[2]]
    mq = statistics.median(rq) if rq else float("nan")
    mb = statistics.median(rb) if rb else float("nan")
    if verbose:
        print(f"    timestamp shift {shift:+d} s (close match {cm:.0%}); archive vol / REST "
              f"{'quote' if spot else 'sum(USD)'} {mq:.4f}, / REST {'base' if spot else 'contracts'} {mb:.4f}", flush=True)
    if abs(mb - 1) < 0.02:
        return shift, ("base" if spot else "contracts")
    if abs(mq - 1) < 0.02:
        return shift, ("quote" if spot else "usd")
    return None, f"volume unit unclear (vs quote {mq:.3f}, vs base/contracts {mb:.3f})"


def cmd_probe(a):
    for spot in (True, False):
        biz = "spot" if spot else "futures_usdt"
        r = calibrate(spot)
        print(f"  -> {biz} calibration: {r}", flush=True)
        for ym in months(time.time() - 40 * 86400, time.time()):
            st, rows = download(biz, "candlesticks_1m", ym, "BTC_USDT")
            span = (f"{time.strftime('%m-%d %H:%M', time.gmtime(rows[0][0]))} .. "
                    f"{time.strftime('%m-%d %H:%M', time.gmtime(rows[-1][0]))} UTC") if rows else ""
            steps = sorted({rows[i + 1][0] - rows[i][0] for i in range(min(50, len(rows) - 1))}) if len(rows) > 1 else []
            print(f"  {biz} candlesticks_1m {ym} BTC_USDT: {st}, {len(rows)} rows {span} step(s) {steps[:3]}", flush=True)
            if spot:
                st, lines = deals_bars("BTC_USDT", ym, 0, 0, peek=3)
                print(f"  spot deals {ym} BTC_USDT: {st} {lines}", flush=True)
    print("PROBE DONE")


def cmd_fill(a):
    uni = json.load(open(os.path.join(a.dir, "universe.json")))
    t0, t1 = uni["t0"], uni["t1"]
    cal = {}
    for spot in (True, False):
        r = calibrate(spot)
        if r[0] is None:
            print(f"ABORT: {'spot' if spot else 'perp'} calibration failed: {r[1]}")
            return
        cal[spot] = r
    print(f"calibration: spot {cal[True]}, perp {cal[False]}", flush=True)
    yms = months(t0, t1)
    cache = os.path.join(a.dir, "gatearch")
    mk = [m for m in uni["markets"] if m["m"] in ("gate_spot", "gate_perp")]
    if a.only:
        mk = [m for m in mk if m["m"] in a.only.split(",")]
    tot = {"files": 0, "filled": 0, "missing": 0, "gap": []}
    for k, m in enumerate(sorted(mk, key=lambda x: -(x.get("qv") or 0))):
        p = os.path.join(a.dir, "bars", m["m"], m["s"].replace("/", "_") + ".json.gz")
        if not os.path.exists(p):
            continue
        with gzip.open(p, "rt") as fh:
            rec = json.load(fh)
        spot = m["m"] == "gate_spot"
        shift, unit = cal[spot]
        n = len(rec["c"])
        got, stat = 0, []
        for ym in yms:
            st, rows = download("spot" if spot else "futures_usdt", "candlesticks_1m", ym, m["s"], cache)
            from_deals = False
            if spot and not rows:   # Gate publishes no spot 1m candles: build them from the month's trades
                st2, rows = deals_bars(m["s"], ym, rec["t0"], rec["t0"] + n * MIN)
                st, from_deals = f"1m {st}, deals {st2}", True
            stat.append(f"{ym} {st}")
            for ts, vol, cl in rows:
                i = int((ts + shift - rec["t0"]) // MIN)
                if 0 <= i < n and rec["c"][i] is None and cl:
                    if from_deals:
                        q = vol
                    elif spot:
                        q = vol * cl if unit == "base" else vol
                    else:
                        q = abs(vol) * (m.get("mult") or 1.0) * cl if unit == "contracts" else vol
                    rec["c"][i], rec["q"][i] = cl, round(q or 0.0, 2)
                    got += 1
        if got:
            rec["gatefill"] = got
            with gzip.open(p + ".tmp", "wt") as fh:
                json.dump(rec, fh, separators=(",", ":"))
            os.replace(p + ".tmp", p)
        first_api = next((i for i in range(n - 1, -1, -1) if rec["c"][i] is not None and
                          all(rec["c"][j] is not None for j in range(max(0, i - 3), i))), None)
        # empty minutes left inside the window (no trade in that minute also counts: thin markets have many)
        empty = sum(1 for x in rec["c"] if x is None)
        tot["files"] += 1
        tot["filled"] += got
        tot["missing"] += 0 if got else 1
        if k < 5 or (k + 1) % 50 == 0 or not got:
            print(f"  [{k + 1}/{len(mk)}] {m['m']:9s} {m['s']:16s} filled {got:6d} min, still empty {empty:6d} / {n} | "
                  f"{'; '.join(stat)}", flush=True)
    print(f"FILL DONE: {tot['files']} gate files, {tot['filled']:,} minutes filled, {tot['missing']} files got nothing "
          f"(window {time.strftime('%m-%d %H:%M', time.gmtime(t0))} .. {time.strftime('%m-%d %H:%M', time.gmtime(t1))} UTC, "
          f"months {', '.join(yms)})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["probe", "fill"])
    ap.add_argument("--dir", default="/tmp/br")
    ap.add_argument("--only", default="", help="gate_spot,gate_perp")
    a = ap.parse_args()
    {"probe": cmd_probe, "fill": cmd_fill}[a.cmd](a)


if __name__ == "__main__":
    main()
