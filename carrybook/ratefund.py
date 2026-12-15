"""Race to borrow (12-15, Jerome): when a coin's spot-margin borrow runs out, does its funding go further negative?
If borrow scarcity leads funding, we can borrow (or position) before the carry gets crowded.

No exchange publishes borrowable-supply history, but the BORROW RATE climbs as a pool is used up, so the rate history
is the scarcity stand-in: Bybit /v5/spot-margin-trade/interest-rate-history (signed, hourly, ~6 months, 30 d per call)
and Binance /sapi/v1/margin/interestRateHistory (signed read-only, daily). Funding = Bybit public settled history.
Read only, no orders. Runs on shortbook-paper (keys as carrybook/borrow_log.py: Bybit env BYBIT_API_KEY/_SECRET or
/data/carry/.bykey, Binance /data/carry/.bnkey).

  python ratefund.py fetch  --dir /data/carry/rf --days 180   # per-coin files DIR/<kind>_<COIN>.json, a rerun resumes
  python ratefund.py report --dir /data/carry/rf > rf.txt

Coins: Bybit USDT perps >= $500k/day whose base is a Bybit margin coin, kept when their settled 24 h funding trail
reached <= -0.3%/day in the window (funding fetched for all candidates first, rates only for kept coins).
Hourly grid per coin: F(h) = settled 24 h funding trail, %/day (negative = longs paid); R(h) = borrow rate %/day
(last known at h); ratio = R(h) / median R over (h-7d, h-1d].
Outcomes from h (no look-ahead in the signal): dF24 / dF72 = F(h+24/72) - F(h); recv72 = funding a LONG receives over
(h, h+72] (%); hit2 = F reaches <= -2%/d within 72 h.
Report: (1) table F bucket x rate-ratio bucket -> n, mean recv72, dF72, hit2 (does scarcity add anything at the same
funding level?); (2) signals with 48 h spacing per coin: SPIKE (ratio >= 3 and R >= 0.3%/d), TREND (F fell >= 0.5%/d
in 24 h and F <= -0.25), BOTH; each vs its F-bucket-matched baseline (uplift), halves; (3) average F path -72..+72 h
around SPIKE and TREND events (does the rate lead funding, or follow it?); (4) Binance daily-rate version of (1)/(2).
"""
import argparse
import bisect
import hashlib
import hmac
import json
import os
import statistics as st
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

DAY, H = 86400, 3600
API = "https://api.bybit.com"
BN = "https://api.binance.com"
KEYDIR = "/data/carry"
_last = [0.0]


def get(url, headers=None, gap=0.12):
    for i in range(4):
        w = _last[0] + gap - time.time()
        if w > 0:
            time.sleep(w)
        _last[0] = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "carry-ratefund", **(headers or {})})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code in (418, 429) or e.code >= 500:
                time.sleep(3 + 3 * i)
                continue
            try:
                return {"_http": e.code, "_body": e.read().decode()[:200]}
            except Exception:  # noqa: BLE001
                return {"_http": e.code}
        except Exception:  # noqa: BLE001
            time.sleep(1 + i)
    return None


def keyfile(name):
    try:
        k, s = [x.strip() for x in open(os.path.join(KEYDIR, name)).read().split("\n")[:2]]
        return (k, s) if k and s else None
    except Exception:  # noqa: BLE001
        return None


def bybit_keys():
    k, s = os.environ.get("BYBIT_API_KEY", ""), os.environ.get("BYBIT_API_SECRET", "")
    return (k, s) if k and s else keyfile(".bykey")


def bybit_signed(keys, path, params):
    k, s = keys
    qs, ts, rw = urlencode(params), str(int(time.time() * 1000)), "10000"
    sig = hmac.new(s.encode(), (ts + k + rw + qs).encode(), hashlib.sha256).hexdigest()
    return get(f"{API}{path}?{qs}", {"X-BAPI-API-KEY": k, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": rw,
                                     "X-BAPI-SIGN": sig})


def binance_signed(keys, path, params):
    k, s = keys
    qs = urlencode(dict(params, timestamp=int(time.time() * 1000), recvWindow=10000))
    qs += "&signature=" + hmac.new(s.encode(), qs.encode(), hashlib.sha256).hexdigest()
    return get(f"{BN}{path}?{qs}", {"X-MBX-APIKEY": k})


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def save(path, obj):
    json.dump(obj, open(path + ".tmp", "w"))
    os.replace(path + ".tmp", path)


# ------------------------------------------------------------------ fetch
def universe():
    t = get(f"{API}/v5/market/tickers?category=linear") or {}
    perps = {r["symbol"][:-4]: r["symbol"] for r in (t.get("result") or {}).get("list") or []
             if r["symbol"].endswith("USDT") and (fnum(r.get("turnover24h")) or 0) >= 5e5}
    m = get(f"{API}/v5/spot-margin-trade/data") or {}
    coins = set()
    for lv in (m.get("result") or {}).get("vipCoinList") or []:
        for c in lv.get("list") or []:
            if str(c.get("borrowable")).lower() in ("true", "1"):
                coins.add(c.get("currency"))
    return {b: s for b, s in perps.items() if b in coins}


def bybit_funding(sym, t0):
    out, end = {}, int(time.time() * 1000)
    for _ in range(60):
        j = get(f"{API}/v5/market/funding/history?category=linear&symbol={sym}&startTime={t0 * 1000}&endTime={end}&limit=200") or {}
        lst = (j.get("result") or {}).get("list") or []
        for x in lst:
            out[int(x["fundingRateTimestamp"]) // 1000] = fnum(x["fundingRate"]) or 0.0
        if len(lst) < 200:
            break
        end = min(int(x["fundingRateTimestamp"]) for x in lst) - 1
    return sorted(out.items())


def bybit_rates(keys, coin, t0, t1):
    out, err = {}, ""
    a = t0
    while a < t1:
        b = min(a + 29 * DAY, t1)
        j = bybit_signed(keys, "/v5/spot-margin-trade/interest-rate-history",
                         {"currency": coin, "startTime": a * 1000, "endTime": b * 1000}) or {}
        if j.get("retCode", 0) != 0 or "_http" in j:
            err = str(j.get("retMsg") or j.get("_body") or j.get("_http"))[:120]
        for x in (j.get("result") or {}).get("list") or []:
            r = fnum(x.get("hourlyBorrowRate"))
            if r is not None:
                out[int(x["timestamp"]) // 1000] = r * 24 * 100
        a = b
    return sorted(out.items()), err


def binance_rates(keys, coin, t0, t1):
    out, err, b = {}, "", t1
    while b > t0:
        a = max(b - 29 * DAY, t0)
        j = binance_signed(keys, "/sapi/v1/margin/interestRateHistory",
                           {"asset": coin, "startTime": a * 1000, "endTime": b * 1000, "limit": 100})
        if isinstance(j, dict):
            err = str(j.get("msg") or j.get("_body") or j.get("_http"))[:120]
            break
        rows = j or []
        for x in rows:
            r = fnum(x.get("dailyInterestRate"))
            if r is not None:
                out[int(x["timestamp"]) // 1000] = r * 100
        if not rows:
            break
        b = a
    return sorted(out.items()), err


def trail_min(rows):
    """Lowest settled 24 h trail (%/day) in a funding list."""
    best, j, acc = 0.0, 0, 0.0
    for t, r in rows:
        acc += r
        while rows[j][0] <= t - DAY:
            acc -= rows[j][1]
            j += 1
        best = min(best, acc * 100)
    return best


def cmd_fetch(a):
    os.makedirs(a.dir, exist_ok=True)
    t1 = int(time.time()) // H * H
    t0 = t1 - a.days * DAY
    up = os.path.join(a.dir, "universe.json")
    uni = json.load(open(up)) if os.path.exists(up) else universe()
    save(up, uni)
    print(f"universe: {len(uni)} Bybit margin coins with a perp >= $500k/day", flush=True)
    for i, (b, sym) in enumerate(sorted(uni.items()), 1):
        p = os.path.join(a.dir, f"fund_{b}.json")
        if not os.path.exists(p):
            save(p, {"sym": sym, "rows": bybit_funding(sym, t0)})
        if i % 25 == 0:
            print(f"  funding {i}/{len(uni)}", flush=True)
    keep = []
    for b in sorted(uni):
        rows = json.load(open(os.path.join(a.dir, f"fund_{b}.json")))["rows"]
        if len(rows) > 6 and trail_min(rows) <= -a.min_trail:
            keep.append(b)
    print(f"kept {len(keep)} coins whose 24 h trail reached <= -{a.min_trail}%/d", flush=True)
    bk, nk = bybit_keys(), keyfile(".bnkey")
    print(f"keys: bybit {'yes' if bk else 'NO'}, binance {'yes' if nk else 'NO'}", flush=True)
    errs = {}
    for i, b in enumerate(keep, 1):
        for kind, keys, fn in (("bybit", bk, bybit_rates), ("binance", nk, binance_rates)):
            p = os.path.join(a.dir, f"{kind}_{b}.json")
            if not keys or os.path.exists(p):
                continue
            rows, err = fn(keys, b, t0, t1)
            save(p, {"rows": rows, "err": err})
            if err and not rows:
                errs[kind] = errs.get(kind, 0) + 1
                if errs[kind] <= 3:
                    print(f"  {kind} {b}: no rows ({err})", flush=True)
        if i % 10 == 0 or i == len(keep):
            print(f"  rates {i}/{len(keep)}", flush=True)
    print("FETCH DONE", flush=True)
    return 0


# ------------------------------------------------------------------ analysis
class Step:
    def __init__(self, rows):
        self.t = [t for t, _ in rows]
        self.v = [v for _, v in rows]

    def at(self, h):
        i = bisect.bisect_right(self.t, h) - 1
        return self.v[i] if i >= 0 else None

    def med(self, a, b):
        i, j = bisect.bisect_right(self.t, a), bisect.bisect_right(self.t, b)
        x = self.v[i:j]
        return st.median(x) if x else None


class Fund:
    def __init__(self, rows):
        self.t = [t for t, _ in rows]
        self.cum = [0.0]
        for _, r in rows:
            self.cum.append(self.cum[-1] + r)

    def win(self, a, b):
        return self.cum[bisect.bisect_right(self.t, b)] - self.cum[bisect.bisect_right(self.t, a)]

    def trail(self, h):
        if not self.t or self.t[0] > h - DAY:
            return None
        return self.win(h - DAY, h) * 100


FB = [(-1e9, -2), (-2, -1), (-1, -0.5), (-0.5, -0.25), (-0.25, 1e9)]
RB = [(0, 1.5), (1.5, 3), (3, 5), (5, 1e9)]


def fbucket(f):
    return next(i for i, (lo, hi) in enumerate(FB) if lo <= f < hi)


def rows_for(a, kind):
    """Every coin-hour (4 h grid) with F, ratio, outcomes."""
    out = []
    uni = json.load(open(os.path.join(a.dir, "universe.json")))
    look, step = (7 * DAY, DAY) if kind == "bybit" else (8 * DAY, DAY)
    for b in sorted(uni):
        fp, rp = os.path.join(a.dir, f"fund_{b}.json"), os.path.join(a.dir, f"{kind}_{b}.json")
        if not (os.path.exists(fp) and os.path.exists(rp)):
            continue
        rr = json.load(open(rp))["rows"]
        fr = json.load(open(fp))["rows"]
        if len(rr) < 10 or len(fr) < 10:
            continue
        R, F = Step(rr), Fund(fr)
        h0 = max(rr[0][0] + look, fr[0][0] + 4 * DAY) // H * H
        h1 = min(rr[-1][0], fr[-1][0]) - 3 * DAY
        h = h0
        while h <= h1:
            f, f24b, r, m = F.trail(h), F.trail(h - DAY), R.at(h), R.med(h - look, h - step)
            if f is not None and f24b is not None and r is not None and m:
                path = {k: F.trail(h + k * H) for k in range(-72, 73, 12)}
                fut = [F.trail(h + k * H) for k in range(4, 73, 4)]
                out.append({"b": b, "h": h, "F": f, "dF24p": f - f24b, "R": r, "ratio": r / m,
                            "dF24": (F.trail(h + DAY) or f) - f, "dF72": (F.trail(h + 3 * DAY) or f) - f,
                            "recv72": -F.win(h, h + 3 * DAY) * 100, "hit2": min([x for x in fut if x is not None] or [f]) <= -2,
                            "path": path})
            h += 4 * H
    return out


def agg(rows):
    if not rows:
        return "n     0"
    return (f"n {len(rows):5d} recv72 {st.mean(r['recv72'] for r in rows):+6.2f}% dF72 {st.mean(r['dF72'] for r in rows):+6.2f} "
            f"hit-2% {sum(r['hit2'] for r in rows) / len(rows):4.0%}")


def events(rows, cond, gap=48 * H):
    ev, last = [], {}
    for r in sorted(rows, key=lambda r: (r["b"], r["h"])):
        if cond(r) and r["h"] - last.get(r["b"], -1e18) >= gap:
            ev.append(r)
            last[r["b"]] = r["h"]
    return ev


def uplift(ev, base):
    by = {}
    for r in base:
        by.setdefault(fbucket(r["F"]), []).append(r)
    d1, d2 = [], []
    for r in ev:
        bb = by.get(fbucket(r["F"])) or []
        if bb:
            d1.append(r["recv72"] - st.mean(x["recv72"] for x in bb))
            d2.append(r["hit2"] - sum(x["hit2"] for x in bb) / len(bb))
    if not d1:
        return ""
    return f" | vs same-F baseline: recv72 {st.mean(d1):+5.2f} pts, hit-2% {100 * st.mean(d2):+4.0f} pts"


def report_kind(a, kind):
    rows = rows_for(a, kind)
    lbl = "Bybit hourly" if kind == "bybit" else "Binance daily"
    print(f"\n######## {lbl} borrow rate vs Bybit funding: {len(rows)} coin-hours (4 h grid), "
          f"{len({r['b'] for r in rows})} coins")
    if not rows:
        return
    print("\n(1) funding level x rate ratio (rate now / its median over the prior week, ex last day)")
    for i, (lo, hi) in enumerate(FB):
        print(f"  F {lo if lo > -1e8 else '':>5}..{hi if hi < 1e8 else '':<5} %/d  all: {agg([r for r in rows if fbucket(r['F']) == i])}")
        for rlo, rhi in RB:
            sub = [r for r in rows if fbucket(r["F"]) == i and rlo <= r["ratio"] < rhi]
            if sub:
                print(f"        ratio {rlo:g}-{rhi if rhi < 1e8 else 'inf'}: {agg(sub)}")
    mid = sorted(r["h"] for r in rows)[len(rows) // 2]
    sigs = [("SPIKE (ratio>=3, R>=0.3%/d)", lambda r: r["ratio"] >= 3 and r["R"] >= 0.3),
            ("SPIKE x5", lambda r: r["ratio"] >= 5 and r["R"] >= 0.3),
            ("TREND (F fell >=0.5 in 24h, F<=-0.25)", lambda r: r["dF24p"] <= -0.5 and r["F"] <= -0.25),
            ("BOTH (spike + F fell >=0.25)", lambda r: r["ratio"] >= 3 and r["R"] >= 0.3 and r["dF24p"] <= -0.25)]
    print("\n(2) signals (one per coin per 48 h) vs baseline at the same funding level")
    evs = {}
    for name, c in sigs:
        ev = events(rows, c)
        evs[name] = ev
        print(f"  {name:<40} {agg(ev)}{uplift(ev, rows)}")
        for hn, part in (("half 1", [r for r in ev if r["h"] < mid]), ("half 2", [r for r in ev if r["h"] >= mid])):
            print(f"     {hn:<37} {agg(part)}{uplift(part, rows)}")
    print("\n(3) average F (%/d) around events, hours -72..+72 (does the rate lead funding or follow it?)")
    print("  " + " " * 32 + "".join(f"{k:>7}" for k in range(-72, 73, 12)))
    for name in (sigs[0][0], sigs[2][0]):
        ev = evs[name]
        if not ev:
            continue
        vals = []
        for k in range(-72, 73, 12):
            x = [r["path"][k] for r in ev if r["path"].get(k) is not None]
            vals.append(f"{st.mean(x):+7.2f}" if x else "      -")
        print(f"  {name[:32]:<32}" + "".join(vals))
    top = sorted(evs[sigs[0][0]], key=lambda r: r["recv72"], reverse=True)[:8]
    print("\n  best SPIKE events: " + "  ".join(f"{r['b']} {time.strftime('%m-%d', time.gmtime(r['h']))} "
                                               f"F{r['F']:+.1f}->recv{r['recv72']:+.1f}%" for r in top))


def cmd_report(a):
    print("race to borrow: does a borrow-rate spike (pool running out) lead deeper negative funding?")
    for kind in ("bybit", "binance"):
        report_kind(a, kind)
    print("RATEFUND DONE")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["fetch", "report"])
    p.add_argument("--dir", default="/data/carry/rf")
    p.add_argument("--days", type=int, default=180)
    p.add_argument("--min-trail", type=float, default=0.3)
    a = p.parse_args(argv)
    return cmd_fetch(a) if a.cmd == "fetch" else cmd_report(a)


if __name__ == "__main__":
    sys.exit(main())
