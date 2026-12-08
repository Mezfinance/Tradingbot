"""Token unlock shorts, step 2: short the perp before a scheduled unlock, cover around it. Research only, public
endpoints, stdlib only, read-only. Three resumable stages (run where Bybit answers: Fly syd):

  python backtest.py events --out /tmp/ul/ev.json                 # unlock events from DefiLlama's free index
  python backtest.py bars   --events /tmp/ul/ev.json --out /tmp/ul/bars.json   # daily perp bars, funding, OI
  python backtest.py report --events /tmp/ul/ev.json --bars /tmp/ul/bars.json > report.txt   # offline

events: DefiLlama emissionsIndex (free) -> every scheduled CLIFF event with tokens > 0 (burns and linear vesting
  left out), merged per coin per UTC day (one unlock listed under 3 categories counts once; pct summed; categories
  kept). Symbol = the index's own tokenPrice symbol, else CoinGecko coins/list by gecko_id. Kept only when the coin
  has a Bybit or Gate USDT perp now and the index price is within 0.5x..2x of the perp's last price (same ticker,
  different coin = left out, listed as DIFFCOIN). pct = tokens / max supply (circ + locked when max is unknown).
bars: per kept coin, daily bars (open/close/turnover) of the Bybit perp (Gate when not on Bybit), funding history,
  Bybit daily open interest; BTCUSDT daily bars for the BTC-hedged column.
report: one trade per event: short at the daily OPEN of day T+E (E = entry offset, days before the unlock day T,
  negative), cover at the daily open of day T+X. Net = (P_in - P_out) / P_in + funding received by the short
  over the hold - 2 x (taker fee + impact), impact = 0.10 x sqrt(size / entry-day turnover) per side (shortbook
  convention). `hedged` = net minus the BTC return over the same window (short alt, long BTC). Rules: the perp must
  have traded >= --min-age days before entry (drops launch-day "unlocks" = new listings, which the shortbook
  covers); one open position per coin (a later event inside an open hold is skipped); size = min(--size,
  --oi-cap x OI at entry, --vol-cap x entry-day turnover). Grid of E x X, then splits for the reference cell:
  unlock size bucket, recipient group, OI now, venue, time halves, ex-top-3, $/day at capped size.
Not priced: borrow (a perp short needs none), liquidation of a 1x short (only near +100%), unlock times within
the day (daily opens), events DefiLlama lists wrongly or late (survivorship: delisted perps are missing).
"""
import argparse
import datetime as dt
import gzip
import json
import math
import os
import statistics as stt
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

D = 86400
UA = {"User-Agent": "Mozilla/5.0 (research)", "Accept-Encoding": "gzip"}
INDEX_URL = "https://defillama-datasets.llama.fi/emissionsIndex"
CG_LIST = "https://api.coingecko.com/api/v3/coins/list"
BYBIT = "https://api.bybit.com/v5/market"
GATE = "https://api.gateio.ws/api/v4/futures/usdt"
PREFIXES = (("1000000", 1_000_000), ("100000", 100_000), ("10000", 10_000), ("1000", 1000))
FEE = 0.00055
INSIDER = {"insiders", "privateSale"}


LAST = {"code": 0}
_FIRST = {}  # id(daily dict) -> first bar time (bars are loaded once per run)


def fetch(url, timeout=30):
    LAST["code"] = 0
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
            b = r.read()
            if b[:2] == b"\x1f\x8b":
                b = gzip.decompress(b)
            return json.loads(b)
    except urllib.error.HTTPError as e:
        LAST["code"] = e.code
        print(f"  ! HTTP {e.code} {url[:110]}", flush=True)
    except Exception as e:  # noqa: BLE001
        print(f"  ! {type(e).__name__} {url[:110]}", flush=True)
    return None


def get(url, params=None, tries=3, pause=0.2):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for a in range(tries):
        j = fetch(url)
        time.sleep(pause)
        if j is not None:
            return j
        if 400 <= LAST["code"] < 500 and LAST["code"] != 429:
            return None  # a bad request won't succeed on retry
        time.sleep(2 * (a + 1))
    return None


def base_mult(sym):
    s = (sym or "").upper()
    for p, m in PREFIXES:
        if s.startswith(p) and len(s) > len(p):
            return s[len(p):], m
    return s, 1


def fnum(x):
    if isinstance(x, (list, tuple)):
        v = [fnum(e) for e in x]
        v = [e for e in v if e is not None]
        return sum(v) if v else None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def day0(ts):
    return int(ts // D) * D


def utc(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc)


# ---------------- perps now ----------------
def perps_now():
    """base -> {'venue','symbol','mult','last','oi'}; Bybit preferred over Gate."""
    out = {}
    j = get(f"{GATE}/contracts")
    for c in j or []:
        name = c.get("name", "")
        if c.get("in_delisting") or not name.endswith("_USDT"):
            continue
        base, mult = base_mult(name[:-5])
        last = fnum(c.get("last_price")) or 0.0
        oi = (fnum(c.get("position_size")) or 0) * (fnum(c.get("quanto_multiplier")) or 0) * last
        out[base] = {"venue": "gate", "symbol": name, "mult": mult, "last": last, "oi": oi}
    j = get(f"{BYBIT}/tickers", {"category": "linear"})
    for t in ((j or {}).get("result") or {}).get("list") or []:
        s = t.get("symbol", "")
        if not s.endswith("USDT"):
            continue
        base, mult = base_mult(s[:-4])
        out[base] = {"venue": "bybit", "symbol": s, "mult": mult, "last": fnum(t.get("lastPrice")) or 0.0,
                     "oi": fnum(t.get("openInterestValue")) or 0.0}
    return out


# ---------------- events ----------------
def build_events(rows, cg, perps, min_pct=0.0):
    """Index rows -> merged per coin-day cliff events on perp coins. Returns (events, diffcoin list)."""
    evs, diff = {}, {}
    for r in rows:
        tp = r.get("tokenPrice") or []
        tp0 = tp[0] if isinstance(tp, list) and tp and isinstance(tp[0], dict) else {}
        sym = (tp0.get("symbol") or cg.get(r.get("gecko_id")) or "").upper()
        base, _ = base_mult(sym)
        p = perps.get(base)
        if not p:
            continue
        price = fnum(tp0.get("price"))
        perp_px = p["last"] / p["mult"] if p.get("last") else None
        if price and perp_px and not (0.5 <= perp_px / price <= 2.0):
            diff[base] = (r.get("name"), price, perp_px)
            continue
        mx = fnum(r.get("maxSupply")) or 0.0
        sup = mx if mx > 0 else (fnum(r.get("circSupply")) or 0) + (fnum(r.get("totalLocked")) or 0)
        if sup <= 0:
            continue
        for e in r.get("events") or []:
            if not isinstance(e, dict) or e.get("unlockType", "cliff") != "cliff":
                continue
            if str(e.get("category")) == "burned":
                continue
            ts = fnum(e.get("timestamp"))
            tok = fnum(e.get("noOfTokens"))
            if ts is None or not tok or tok <= 0:
                continue
            if ts > 1e12:
                ts /= 1000
            k = (base, day0(ts))
            v = evs.setdefault(k, {"base": base, "day": day0(ts), "ts": ts, "pct": 0.0, "cats": [],
                                   "slug": r.get("protocolSlug"), "venue": p["venue"], "symbol": p["symbol"],
                                   "oi_now": p["oi"]})
            v["pct"] += tok / sup * 100
            c = str(e.get("category") or "?")
            if c not in v["cats"]:
                v["cats"].append(c)
    out = sorted((v for v in evs.values() if v["pct"] >= min_pct), key=lambda v: v["day"])
    return out, diff


def cmd_events(a):
    print("perps now ...", flush=True)
    perps = perps_now()
    print(f"  {len(perps)} bases with a Bybit/Gate USDT perp", flush=True)
    print("DefiLlama index ...", flush=True)
    j = get(INDEX_URL)
    rows = (j or {}).get("data") if isinstance(j, dict) else j
    if not rows:
        print("no index data; stop")
        return 1
    cg = {}
    jc = get(CG_LIST)
    for c in jc or []:
        if isinstance(c, dict):
            cg[c.get("id")] = (c.get("symbol") or "").upper()
    ev, diff = build_events(rows, cg, perps, a.min_pct)
    now = time.time()
    past = [e for e in ev if e["day"] <= now]
    print(f"  index {len(rows)} protocols; merged cliff events >= {a.min_pct}% on perp coins: {len(ev)} "
          f"({len(past)} past, coins {len({e['base'] for e in ev})})")
    print(f"  DIFFCOIN (same ticker, price off > 2x, left out): {len(diff)}")
    for b, (n, p1, p2) in sorted(diff.items())[:30]:
        print(f"    {b:<10} index '{n}' ${p1:.6g} vs perp ${p2:.6g}")
    with open(a.out, "w") as f:
        json.dump({"events": ev, "perps": perps, "diffcoin": sorted(diff)}, f)
    print(f"saved {a.out}")
    return 0


# ---------------- bars ----------------
def bybit_daily(sym, start, end):
    out = {}
    s = start
    while s < end:
        e = min(end, s + 900 * D)
        j = get(f"{BYBIT}/kline", {"category": "linear", "symbol": sym, "interval": "D", "start": s * 1000,
                                   "end": e * 1000, "limit": 1000})
        for r in ((j or {}).get("result") or {}).get("list") or []:
            t = int(r[0]) // 1000
            out[t] = (float(r[1]), float(r[4]), float(r[6]))  # open, close, turnover USD
        s = e
    return out


def bybit_funding(sym, start, end):
    out, e = {}, end
    for _ in range(40):
        j = get(f"{BYBIT}/funding/history", {"category": "linear", "symbol": sym, "endTime": e * 1000, "limit": 200})
        lst = ((j or {}).get("result") or {}).get("list") or []
        if not lst:
            break
        for r in lst:
            out[int(r["fundingRateTimestamp"]) // 1000] = float(r["fundingRate"])
        e = min(int(r["fundingRateTimestamp"]) // 1000 for r in lst) - 1
        if e < start or len(lst) < 200:
            break
    return out


def bybit_oi(sym, start, end):
    out, s = {}, start
    while s < end:
        e = min(end, s + 190 * D)
        j = get(f"{BYBIT}/open-interest", {"category": "linear", "symbol": sym, "intervalTime": "1d",
                                           "startTime": s * 1000, "endTime": e * 1000, "limit": 200})
        for r in ((j or {}).get("result") or {}).get("list") or []:
            out[int(r["timestamp"]) // 1000] = float(r["openInterest"])  # in coins (contract units)
        s = e
    return out


def gate_daily(sym, start, end):
    out, s = {}, start
    while s < end:
        e = min(end, s + 1900 * D)
        j = get(f"{GATE}/candlesticks", {"contract": sym, "interval": "1d", "from": s, "to": e})
        for r in j or []:
            out[int(r["t"])] = (float(r["o"]), float(r["c"]), float(r.get("sum") or 0))
        s = e
    return out


def gate_funding(sym, start, end):
    """30-day windows (1 h funding coins stay under the 1000-row limit); if Gate refuses the window form,
    fall back to the latest 1000 settlements without from/to."""
    out, s, bad = {}, start, 0
    while s < end:
        e = min(end, s + 30 * D)
        j = get(f"{GATE}/funding_rate", {"contract": sym, "limit": 1000, "from": s, "to": e})
        if j is None:
            bad += 1
            if bad >= 2 and not out:
                break
        for r in j or []:
            out[int(r["t"])] = float(r["r"])
        s = e
    if not out:
        for r in get(f"{GATE}/funding_rate", {"contract": sym, "limit": 1000}) or []:
            out[int(r["t"])] = float(r["r"])
    return out


def cmd_bars(a):
    ev = json.load(open(a.events))
    events = ev["events"]
    now = int(time.time())
    start = now - int(a.days * D) - 45 * D
    bars = json.load(open(a.out)) if a.resume and os.path.exists(a.out) else {}
    coins = {}
    for e in events:
        if start + 45 * D <= e["day"] <= now:
            coins[e["base"]] = (e["venue"], e["symbol"])
    print(f"coins with past events in window: {len(coins)}", flush=True)
    if "BTC" not in bars:
        bars["BTC"] = {"venue": "bybit", "daily": {str(k): v for k, v in bybit_daily("BTCUSDT", start, now).items()}}
    for i, (b, (venue, sym)) in enumerate(sorted(coins.items()), 1):
        if b in bars:
            continue
        if venue == "bybit":
            daily, fund, oi = bybit_daily(sym, start, now), bybit_funding(sym, start, now), bybit_oi(sym, start, now)
        else:
            daily, fund, oi = gate_daily(sym, start, now), gate_funding(sym, start, now), {}
        bars[b] = {"venue": venue, "symbol": sym, "daily": {str(k): v for k, v in daily.items()},
                   "funding": {str(k): v for k, v in fund.items()}, "oi": {str(k): v for k, v in oi.items()}}
        print(f"  {i}/{len(coins)} {b:<10} {venue} days {len(daily)} funding {len(fund)} oi {len(oi)}", flush=True)
        if i % 10 == 0:
            json.dump(bars, open(a.out, "w"))
    json.dump(bars, open(a.out, "w"))
    print(f"saved {a.out}")
    return 0


# ---------------- report ----------------
def trade(e, coin, btc, E, X, size, oi_cap, vol_cap, min_age, stop=0.0, floor=None):
    """One short. Returns dict or (None, reason). stop > 0: if a daily CLOSE is >= entry x (1 + stop), cover at
    the next day's open (can gap past the stop). floor: net never below it (1x isolated: margin lost, -1.0)."""
    daily = coin["daily"]
    t_in, t_out = e["day"] + E * D, e["day"] + X * D
    bin_, bout = daily.get(str(t_in)), daily.get(str(t_out))
    if not bin_ or not bout:
        return None, "no bar"
    first = _FIRST.get(id(daily))
    if first is None:
        first = _FIRST[id(daily)] = min(int(k) for k in daily)
    if t_in - first < min_age * D:
        return None, "young perp"
    p_in, p_out, turn = bin_[0], bout[0], bin_[2]
    if p_in <= 0 or p_out <= 0:
        return None, "no bar"
    stopped = False
    if stop > 0:
        t = t_in
        while t < t_out - D:
            b, nb = daily.get(str(t)), daily.get(str(t + D))
            if b and nb and b[1] >= p_in * (1 + stop):
                t_out, p_out, stopped = t + D, nb[0], True
                break
            t += D
    fund = sum(r for k, r in coin.get("funding", {}).items() if t_in < int(k) <= t_out)
    cap = size
    oi = coin.get("oi", {}).get(str(t_in))
    if oi:
        cap = min(cap, oi_cap * oi * p_in)
    if turn > 0:
        cap = min(cap, vol_cap * turn)
    cap = max(cap, 0.0)
    imp = 0.10 * math.sqrt(cap / turn) if turn > 0 and cap > 0 else 0.05
    imp = min(imp, 0.05)
    net = (p_in - p_out) / p_in + fund - 2 * (FEE + imp)
    if floor is not None:
        net = max(net, floor)
    hedged = None
    b_in, b_out = btc.get(str(t_in)), btc.get(str(t_out))
    if b_in and b_out:
        hedged = net + (b_out[0] - b_in[0]) / b_in[0] - 2 * FEE
    return {"base": e["base"], "day": e["day"], "pct": e["pct"], "cats": e["cats"], "venue": coin["venue"],
            "oi_now": e.get("oi_now", 0), "net": net, "hedged": hedged, "fund": fund, "size": cap,
            "usd": net * cap, "t_in": t_in, "t_out": t_out, "stopped": stopped}, None


def run_cell(events, bars, E, X, a, filt=None, stop=0.0, floor=None):
    btc = bars.get("BTC", {}).get("daily", {})
    busy, out, why = {}, [], {}
    for e in events:
        if filt and not filt(e):
            continue
        coin = bars.get(e["base"])
        if not coin:
            why["no bars"] = why.get("no bars", 0) + 1
            continue
        t_in = e["day"] + E * D
        if busy.get(e["base"], -1) >= t_in:
            why["overlap"] = why.get("overlap", 0) + 1
            continue
        r, w = trade(e, coin, btc, E, X, a.size, a.oi_cap, a.vol_cap, a.min_age, stop, floor)
        if r is None:
            why[w] = why.get(w, 0) + 1
            continue
        busy[e["base"]] = e["day"] + X * D
        out.append(r)
    return out, why


def stats(rs, key="net"):
    v = [r[key] for r in rs if r.get(key) is not None]
    if not v:
        return "n 0"
    srt = sorted(v)
    ex3 = sorted(v, reverse=True)[3:] if len(v) > 5 else v
    sd = stt.pstdev(v) if len(v) > 1 else 0
    t = (stt.mean(v) / (sd / math.sqrt(len(v)))) if sd > 0 else 0
    return (f"n {len(v):4d} mean {stt.mean(v)*100:+6.2f}% med {srt[len(v)//2]*100:+6.2f}% "
            f"win {sum(1 for x in v if x > 0)/len(v)*100:3.0f}% t {t:+5.1f} ex-top3 {stt.mean(ex3)*100:+6.2f}%")


def cmd_report(a):
    ev = json.load(open(a.events))
    bars = json.load(open(a.bars))
    now = time.time()
    lo = now - a.days * D
    events = [e for e in ev["events"] if lo <= e["day"] <= now - 15 * D and e["pct"] >= a.min_pct]
    span = max(1.0, (now - 15 * D - lo) / D)
    print(f"events: {len(events)} merged cliff unlocks >= {a.min_pct}% of supply, {utc(lo).date()} .. "
          f"{utc(now - 15 * D).date()} ({span:.0f} d), coins {len({e['base'] for e in events})}; "
          f"size ${a.size:,.0f} capped at {a.oi_cap*100:g}% OI / {a.vol_cap*100:g}% day turnover; "
          f"perp age >= {a.min_age} d")
    print(f"DIFFCOIN left out: {', '.join(ev.get('diffcoin', [])) or '-'}\n")
    Es = [int(x) for x in a.entries.split(",")]
    Xs = [int(x) for x in a.exits.split(",")]
    print("GRID  net per trade (short alt) | hedged (short alt, long BTC)")
    for E in Es:
        for X in Xs:
            if X <= E:
                continue
            rs, _ = run_cell(events, bars, E, X, a)
            print(f"  E {E:+3d} X {X:+3d}  {stats(rs)}  | hedged {stats(rs, 'hedged')[7:]}")
    E, X = a.ref_e, a.ref_x
    rs, why = run_cell(events, bars, E, X, a)
    print(f"\nREFERENCE CELL E {E:+d} X {X:+d}: {stats(rs)}")
    print(f"  skipped: {why}")
    print(f"  hedged: {stats(rs, 'hedged')}")
    tot = sum(r["usd"] for r in rs)
    print(f"  $ at capped size: total ${tot:,.0f} = ${tot/span:,.0f}/day; median size ${sorted(r['size'] for r in rs)[len(rs)//2] if rs else 0:,.0f}")

    def show(label, f):
        sub, _ = run_cell(events, bars, E, X, a, f)
        print(f"  {label:<28} {stats(sub)}  ${sum(r['usd'] for r in sub)/span:,.0f}/d")

    print("\n  by unlock size (% of supply):")
    for lo_, hi_ in ((0.5, 1), (1, 2), (2, 5), (5, 1e9)):
        show(f"{lo_}-{hi_ if hi_ < 1e9 else 'inf'}%", lambda e, lo_=lo_, hi_=hi_: lo_ <= e["pct"] < hi_)
    print("  by recipient:")
    show("insiders / private sale", lambda e: bool(INSIDER & set(e["cats"])))
    show("other only", lambda e: not (INSIDER & set(e["cats"])))
    print("  by OI now:")
    show("OI >= $10M", lambda e: e.get("oi_now", 0) >= 10e6)
    show("OI $1-10M", lambda e: 1e6 <= e.get("oi_now", 0) < 10e6)
    show("OI < $1M", lambda e: e.get("oi_now", 0) < 1e6)
    print("  by venue:")
    show("bybit", lambda e: e["venue"] == "bybit")
    show("gate only", lambda e: e["venue"] == "gate")
    mid = lo + (now - 15 * D - lo) / 2
    print("  time halves:")
    show(f"first half (< {utc(mid).date()})", lambda e: e["day"] < mid)
    show("second half", lambda e: e["day"] >= mid)
    print("\n  top 10 and bottom 10 trades:")
    for r in sorted(rs, key=lambda r: -r["net"])[:10] + sorted(rs, key=lambda r: r["net"])[:10]:
        print(f"    {utc(r['day']).date()} {r['base']:<10} {r['pct']:5.2f}% {','.join(r['cats'])[:28]:<28} "
              f"net {r['net']*100:+7.2f}% fund {r['fund']*100:+5.2f}% size ${r['size']:,.0f}")
    return 0


# ---------------- check (one cell in depth) ----------------
def boot_ci(rs, key, reps=2000, seed=0):
    """90% range of the mean, resampling whole entry MONTHS (trades in one month move together)."""
    import random
    by = {}
    for r in rs:
        if r.get(key) is not None:
            by.setdefault(utc(r["t_in"]).strftime("%Y-%m"), []).append(r[key])
    ms = list(by.values())
    if len(ms) < 2:
        return None, None
    rnd, out = random.Random(seed), []
    for _ in range(reps):
        tot = n = 0
        for _ in ms:
            g = ms[rnd.randrange(len(ms))]
            tot += sum(g)
            n += len(g)
        out.append(tot / n)
    out.sort()
    return out[int(0.05 * reps)], out[int(0.95 * reps) - 1]


def add_excess(rs, events, bars, a, E, X, stop, floor):
    """excess = trade net minus the mean net of every OTHER coin shorted on the same entry/exit days, same rules,
    coins with an unlock inside [entry - 30 d, exit + 30 d] left out (same-day alt-short control)."""
    btc = bars.get("BTC", {}).get("daily", {})
    ev_days = {}
    for e in events:
        ev_days.setdefault(e["base"], []).append(e["day"])
    cache = {}
    for r in rs:
        key = r["t_in"]
        if key not in cache:
            vals = []
            for b, coin in bars.items():
                if b == "BTC" or b == r["base"]:
                    continue
                if any(key - 30 * D <= d <= key + (X - E + 30) * D for d in ev_days.get(b, [])):
                    continue
                fake = {"base": b, "day": key - E * D, "pct": 0, "cats": [], "oi_now": 0}
                c, _ = trade(fake, coin, btc, E, X, a.size, a.oi_cap, a.vol_cap, a.min_age, stop, floor)
                if c:
                    vals.append(c["net"])
            cache[key] = (stt.mean(vals), len(vals)) if vals else (None, 0)
        m, n = cache[key]
        r["ctrl"] = m
        r["ctrl_n"] = n
        r["excess"] = r["net"] - m if m is not None else None


def line(rs, key):
    v = [r[key] for r in rs if r.get(key) is not None]
    if not v:
        return "n    0"
    lo, hi = boot_ci(rs, key)
    srt = sorted(v)
    ci = f"90% [{lo*100:+6.2f}, {hi*100:+6.2f}]" if lo is not None else "90% [   n/a   ]"
    flag = "  <- low end < 0" if lo is not None and lo < 0 else ""
    return (f"n {len(v):4d} mean {stt.mean(v)*100:+6.2f}% med {srt[len(v)//2]*100:+6.2f}% "
            f"win {sum(1 for x in v if x > 0)/len(v)*100:3.0f}% {ci}{flag}")


def cmd_check(a):
    ev = json.load(open(a.events))
    bars = json.load(open(a.bars))
    now = time.time()
    lo = now - a.days * D
    all_ev = ev["events"]
    events = [e for e in all_ev if lo <= e["day"] <= now - 15 * D and e["pct"] >= a.min_pct]
    span = max(1.0, (now - 15 * D - lo) / D)
    E, X = a.e, a.x
    print(f"CHECK E {E:+d} X {X:+d}: short at the daily open {-E} d before the unlock day, cover at the open {X} d "
          f"after; {len(events)} events >= {a.min_pct}% of supply, {span:.0f} d; size ${a.size:,.0f} capped "
          f"{a.oi_cap*100:g}% OI / {a.vol_cap*100:g}% turnover; 90% = month-block bootstrap of the mean")
    print("excess = net minus the same-day mean of every other coin (no unlock within 30 d) shorted on the same "
          "days = is it the unlock, or just shorting alts in that window?\n")
    variants = [("as backtested (no stop)", 0.0, None), ("1x isolated cap (loss <= -100%)", 0.0, -1.0)]
    variants += [(f"stop: close >= +{s*100:g}%, cover next open", s, None) for s in a.stops]
    for label, stop, floor in variants:
        rs, why = run_cell(events, bars, E, X, a, stop=stop, floor=floor)
        add_excess(rs, all_ev, bars, a, E, X, stop, floor)
        nst = sum(1 for r in rs if r["stopped"])
        print(f"=== {label}   (skipped {why}; stopped {nst})")
        print(f"  ALL   raw     {line(rs, 'net')}   ${sum(r['usd'] for r in rs)/span:,.0f}/d")
        print(f"        hedged  {line(rs, 'hedged')}")
        print(f"        excess  {line(rs, 'excess')}")
        years = sorted({utc(r["t_in"]).year for r in rs})
        mid = lo + (now - 15 * D - lo) / 2
        groups = [(str(y), lambda r, y=y: utc(r["t_in"]).year == y) for y in years]
        groups += [(f"half 1 (< {utc(mid).date()})", lambda r: r["day"] < mid), ("half 2", lambda r: r["day"] >= mid)]
        groups += [("OI now >= $10M", lambda r: r["oi_now"] >= 10e6), ("OI now $1-10M", lambda r: 1e6 <= r["oi_now"] < 10e6),
                   ("OI now < $1M", lambda r: r["oi_now"] < 1e6)]
        groups += [(f"unlock {l}-{h if h < 1e9 else 'inf'}%", lambda r, l=l, h=h: l <= r["pct"] < h)
                   for l, h in ((0.5, 1), (1, 2), (2, 5), (5, 1e9))]
        groups += [("insiders / private sale", lambda r: bool(INSIDER & set(r["cats"]))),
                   ("other only", lambda r: not (INSIDER & set(r["cats"]))),
                   ("bybit", lambda r: r["venue"] == "bybit"), ("gate only", lambda r: r["venue"] == "gate")]
        for g, f in groups:
            sub = [r for r in rs if f(r)]
            print(f"  {g:<24} raw    {line(sub, 'net')}   ${sum(r['usd'] for r in sub)/span:,.0f}/d")
            print(f"  {'':<24} hedged {line(sub, 'hedged')}")
            print(f"  {'':<24} excess {line(sub, 'excess')}")
        print("  worst 10:")
        for r in sorted(rs, key=lambda r: r["net"])[:10]:
            c = r["ctrl"] * 100 if r.get("ctrl") is not None else float("nan")
            print(f"    {utc(r['day']).date()} {r['base']:<10} {r['pct']:5.2f}% net {r['net']*100:+8.2f}% "
                  f"fund {r['fund']*100:+6.2f}% ctrl {c:+6.2f}% size ${r['size']:,.0f}{' STOPPED' if r['stopped'] else ''}")
        print()
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("events")
    p.add_argument("--out", default="/tmp/ul/ev.json")
    p.add_argument("--min-pct", type=float, default=0.1)
    p = sp.add_parser("bars")
    p.add_argument("--events", default="/tmp/ul/ev.json")
    p.add_argument("--out", default="/tmp/ul/bars.json")
    p.add_argument("--days", type=float, default=730)
    p.add_argument("--resume", action="store_true")
    p = sp.add_parser("report")
    p.add_argument("--events", default="/tmp/ul/ev.json")
    p.add_argument("--bars", default="/tmp/ul/bars.json")
    p.add_argument("--days", type=float, default=730)
    p.add_argument("--min-pct", type=float, default=0.5)
    p.add_argument("--entries", default="-30,-14,-7,-3,-1")
    p.add_argument("--exits", default="0,1,3,7,14")
    p.add_argument("--ref-e", type=int, default=-14)
    p.add_argument("--ref-x", type=int, default=1)
    p.add_argument("--size", type=float, default=50000)
    p.add_argument("--oi-cap", type=float, default=0.02)
    p.add_argument("--vol-cap", type=float, default=0.02)
    p.add_argument("--min-age", type=int, default=30)
    p = sp.add_parser("check")
    p.add_argument("--events", default="/tmp/ul/ev.json")
    p.add_argument("--bars", default="/tmp/ul/bars.json")
    p.add_argument("--days", type=float, default=730)
    p.add_argument("--min-pct", type=float, default=0.5)
    p.add_argument("--e", type=int, default=-30)
    p.add_argument("--x", type=int, default=14)
    p.add_argument("--stops", type=lambda v: [float(x) for x in v.split(",") if x], default=[0.25, 0.5])
    p.add_argument("--size", type=float, default=50000)
    p.add_argument("--oi-cap", type=float, default=0.02)
    p.add_argument("--vol-cap", type=float, default=0.02)
    p.add_argument("--min-age", type=int, default=30)
    a = ap.parse_args(argv)
    return {"events": cmd_events, "bars": cmd_bars, "report": cmd_report, "check": cmd_check}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
