"""Listing-day gap backtest: a Solana token gets a new CEX perp while transfers are closed. Long it on Solana, short
the perp at the premium, close both when the gap collapses. Research only, public endpoints, stdlib only.

Three stages, each resumable and fail-soft (run where the exchanges answer: Fly syd, Bybit blocks US IPs):

  python gapscan.py events --days 175 --out ev.json            # new perps on 7 venues -> Solana tokens
  python gapscan.py bars   --events ev.json --out bars.jsonl   # 5m perp bars + funding + 5m DEX bars per event
  python gapscan.py report --bars bars.jsonl > report.txt      # gap size/length + trade grid (offline)

events: every USDT perp now listed on Bybit, Binance, OKX, Bitget, Gate, MEXC, KuCoin with its listing time
(venue field). A base counts when a listing on any venue falls in the last --days days; `first` = no older perp on
these venues (the case where no CEX holds coins yet). Solana check = DexScreener: Solana share of the symbol's DEX
volume >= --min-sol-share, mint = the Solana pool with most liquidity. Delisted perps are missing (survivorship).

bars: per event, perp 5m bars from listing-2h to listing+--win-h (1h bars where a venue keeps no 5m history that
far back), funding settlements in the window, and GeckoTerminal 5m bars of the token's top Solana pools (free API:
last ~6 months only; the pool with most volume in the window is used). Listing time is moved to the first traded
perp bar. Events whose perp/DEX price ratio is off by >2x (wrong mint) are flagged `mismatch` and dropped.

report: gap g = perp close / mult / DEX close - 1 at each perp bar close (DEX close carried <= 30 min).
  Part 1 per event and by venue x first/later: g at 5m/1h/6h/24h/72h, max g in 24h, hours until g < 1% after the max.
  Part 2 trade grid: decide at a bar close, fill both legs at the NEXT bar's closes (one bar of delay). Enter when
  g >= E, exit when g <= X or at the hold cap. Net = DEX leg + short perp leg + funding received by the short,
  minus per side: DEX fee (--dex-fee) + impact, perp taker fee (--perp-fee) + impact. Impact = max(0.10 *
  sqrt(S / 24 h volume after listing), S / (half the pool's reserve NOW)), capped at 10% (above it: unfillable,
  not traded). Return is on the notional of one leg; capital is ~2x (DEX leg + 1x perp margin).
  $/day = sum of net $ at size S over all events / days covered. Halves split events by listing time.
Not priced: Solana fees, borrow (none needed), perp liquidation risk on the short (a 1x short is liquidated near
+100%; the DEX leg offsets the loss but sits on another venue), and deposit status (no history; collapse time is
read off the gap itself).
"""
import argparse
import json
import math
import os
import statistics as st
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

H, D, M5 = 3600, 86400, 300
UA = {"User-Agent": "Mozilla/5.0 (research)"}
GT = "https://api.geckoterminal.com/api/v2/networks/solana"
PREFIXES = (("1000000", 1_000_000), ("100000", 100_000), ("10000", 10_000), ("1000", 1000), ("k", 1000))
VENUES = ("bybit", "binance", "okx", "bitget", "gate", "mexc", "kucoin")
ERRORS = {}


def get(url, params=None, tag="?", tries=3):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    for a in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            ERRORS[tag] = f"HTTP {e.code} {url[:100]}"
            if e.code in (429, 418) or e.code >= 500:
                time.sleep(3 * (a + 1))
                continue
            return None
        except Exception as e:  # noqa: BLE001
            ERRORS[tag] = f"{type(e).__name__} {url[:100]}"
            time.sleep(1.5)
    return None


def fnum(x):
    try:
        return float(x)
    except Exception:  # noqa: BLE001
        return None


def base_of(name):
    name = (name or "").upper()
    for p, m in PREFIXES:
        rest = name[len(p):]
        if name.startswith(p.upper()) and rest and rest[0].isalpha():
            return rest, m
    return {"XBT": "BTC"}.get(name, name), 1


def ms_or_s(t):
    t = fnum(t)
    if not t:
        return None
    return int(t // 1000) if t > 1e11 else int(t)


# ------------------------------------------------------------------ 1. perp lists
def list_bybit():
    out, cursor = [], ""
    for _ in range(10):
        p = {"category": "linear", "limit": 1000}
        if cursor:
            p["cursor"] = cursor
        r = (get("https://api.bybit.com/v5/market/instruments-info", p, "bybit") or {}).get("result") or {}
        for s in r.get("list") or []:
            if s.get("quoteCoin") == "USDT" and s.get("contractType") == "LinearPerpetual":
                out.append({"symbol": s["symbol"], "raw": s.get("baseCoin"), "listed": ms_or_s(s.get("launchTime"))})
        cursor = r.get("nextPageCursor") or ""
        if not cursor:
            break
    return out


def list_binance():
    d = get("https://fapi.binance.com/fapi/v1/exchangeInfo", tag="binance") or {}
    return [{"symbol": s["symbol"], "raw": s.get("baseAsset"), "listed": ms_or_s(s.get("onboardDate"))}
            for s in d.get("symbols") or []
            if s.get("quoteAsset") == "USDT" and s.get("contractType") == "PERPETUAL"]


def list_okx():
    d = get("https://www.okx.com/api/v5/public/instruments", {"instType": "SWAP"}, "okx") or {}
    return [{"symbol": s["instId"], "raw": s["instId"].split("-")[0], "listed": ms_or_s(s.get("listTime")),
             "ct": fnum(s.get("ctVal"))}
            for s in d.get("data") or [] if s.get("instId", "").endswith("-USDT-SWAP")]


def list_bitget():
    d = get("https://api.bitget.com/api/v2/mix/market/contracts", {"productType": "USDT-FUTURES"}, "bitget") or {}
    return [{"symbol": s["symbol"], "raw": s.get("baseCoin"), "listed": ms_or_s(s.get("launchTime"))}
            for s in d.get("data") or [] if s.get("quoteCoin") == "USDT"]


def list_gate():
    d = get("https://api.gateio.ws/api/v4/futures/usdt/contracts", tag="gate") or []
    return [{"symbol": s["name"], "raw": s["name"].split("_")[0],
             "listed": ms_or_s(s.get("launch_time") or s.get("create_time"))}
            for s in d if isinstance(s, dict) and s.get("name", "").endswith("_USDT")]


def list_mexc():
    d = get("https://contract.mexc.com/api/v1/contract/detail", tag="mexc") or {}
    return [{"symbol": s["symbol"], "raw": s["symbol"][:-5], "listed": ms_or_s(s.get("createTime"))}
            for s in d.get("data") or [] if s.get("symbol", "").endswith("_USDT")]


def list_kucoin():
    d = get("https://api-futures.kucoin.com/api/v1/contracts/active", tag="kucoin") or {}
    return [{"symbol": s["symbol"], "raw": s.get("baseCurrency"), "listed": ms_or_s(s.get("firstOpenDate"))}
            for s in d.get("data") or [] if s.get("symbol", "").endswith("USDTM")]


LISTERS = {"bybit": list_bybit, "binance": list_binance, "okx": list_okx, "bitget": list_bitget,
           "gate": list_gate, "mexc": list_mexc, "kucoin": list_kucoin}


def solana_token(base):
    """{mint, sol_vol, all_vol, liq} from DexScreener search for the base symbol, or None."""
    r = get("https://api.dexscreener.com/latest/dex/search", {"q": base}, "dexscreener") or {}
    by_chain, best = {}, None
    for p in r.get("pairs") or []:
        bt = p.get("baseToken") or {}
        if (bt.get("symbol") or "").upper() != base.upper():
            continue
        vol = fnum((p.get("volume") or {}).get("h24")) or 0
        by_chain[p.get("chainId")] = by_chain.get(p.get("chainId"), 0) + vol
        liq = fnum((p.get("liquidity") or {}).get("usd")) or 0
        if p.get("chainId") == "solana" and (best is None or liq > best[1]):
            best = (bt.get("address"), liq)
    if not by_chain or not best:
        return None
    return {"mint": best[0], "liq": best[1], "sol_vol": by_chain.get("solana", 0), "all_vol": sum(by_chain.values())}


def build_events(perps, since, now):
    """perps: {venue: [{symbol, raw, listed}]} -> (events, bases) for bases with a listing in [since, now]."""
    first_any = {}
    rows = []
    for v, lst in perps.items():
        for p in lst:
            base, mult = base_of(p["raw"])
            if not p.get("listed"):
                continue
            rows.append({**p, "venue": v, "base": base, "mult": mult})
            first_any[base] = min(first_any.get(base, p["listed"]), p["listed"])
    events = []
    for r in rows:
        if since <= r["listed"] <= now:
            events.append({"base": r["base"], "venue": r["venue"], "symbol": r["symbol"], "mult": r["mult"],
                           "listed": r["listed"], "first": r["listed"] == first_any[r["base"]],
                           "ct": r.get("ct")})
    events.sort(key=lambda e: e["listed"])
    return events, sorted({e["base"] for e in events})


def stage_events(a):
    now = time.time()
    since = now - a.days * D
    perps = {}
    for v in VENUES:
        perps[v] = LISTERS[v]() or []
        n_new = sum(1 for p in perps[v] if p.get("listed") and p["listed"] >= since)
        n_none = sum(1 for p in perps[v] if not p.get("listed"))
        print(f"{v:8} perps {len(perps[v]):5}  new in {a.days} d {n_new:4}  no listing time {n_none:4}"
              + (f"  last error: {ERRORS[v]}" if v in ERRORS and not perps[v] else ""), flush=True)
    events, bases = build_events(perps, since, now)
    print(f"{len(events)} new listings on {len(bases)} bases; checking Solana on DexScreener ...", flush=True)
    sol, skipped = {}, {}
    for i, b in enumerate(bases):
        t = solana_token(b)
        time.sleep(0.25)
        if not t:
            skipped[b] = "no solana pair"
        elif t["sol_vol"] < a.min_sol_share * t["all_vol"]:
            skipped[b] = f"solana share {t['sol_vol'] / max(t['all_vol'], 1):.0%}"
        else:
            sol[b] = t
        if (i + 1) % 50 == 0:
            print(f"  {i + 1}/{len(bases)} checked, {len(sol)} Solana", flush=True)
    keep = [dict(e, **{"mint": sol[e["base"]]["mint"]}) for e in events if e["base"] in sol]
    with open(a.out, "w") as f:
        json.dump({"ts": now, "since": since, "days": a.days, "events": keep, "skipped": skipped}, f, indent=1)
    print(f"\nSOLANA EVENTS: {len(keep)} listings on {len(sol)} tokens (first CEX perp: "
          f"{sum(e['first'] for e in keep)})")
    for v in VENUES:
        ev = [e for e in keep if e["venue"] == v]
        print(f"  {v:8} {len(ev):4}  first {sum(e['first'] for e in ev):4}")
    print(f"wrote {a.out}")


# ------------------------------------------------------------------ 2. bars
def windows(a, b, step):
    t = a
    while t < b:
        yield t, min(b, t + step)
        t += step


def perp_bars(v, sym, a, b, iv):
    """{open_ts: (close, quote_volume)} for [a, b); iv 300 or 3600."""
    out = {}
    m = iv // 60
    if v == "bybit":
        for s, e in windows(a, b, 1000 * iv):
            r = (get("https://api.bybit.com/v5/market/kline", {"category": "linear", "symbol": sym, "interval": str(m),
                                                               "start": s * 1000, "end": e * 1000, "limit": 1000},
                     v) or {}).get("result") or {}
            for k in r.get("list") or []:
                out[int(k[0]) // 1000] = (fnum(k[4]), fnum(k[6]) or 0)
    elif v == "binance":
        for s, e in windows(a, b, 1500 * iv):
            for k in get("https://fapi.binance.com/fapi/v1/klines", {"symbol": sym, "interval": f"{m}m" if m < 60 else "1h",
                                                                      "startTime": s * 1000, "endTime": e * 1000,
                                                                      "limit": 1500}, v) or []:
                out[int(k[0]) // 1000] = (fnum(k[4]), fnum(k[7]) or 0)
    elif v == "okx":
        after = b * 1000
        for _ in range(int((b - a) / iv / 100) + 3):
            d = (get("https://www.okx.com/api/v5/market/history-candles",
                     {"instId": sym, "bar": f"{m}m" if m < 60 else "1H", "after": after, "limit": 100}, v) or {}).get("data") or []
            for k in d:
                out[int(k[0]) // 1000] = (fnum(k[4]), fnum(k[7]) if len(k) > 7 else 0)
            if not d or int(d[-1][0]) // 1000 <= a:
                break
            after = int(d[-1][0])
            time.sleep(0.12)
    elif v == "bitget":
        for s, e in windows(a, b, 200 * iv):
            d = (get("https://api.bitget.com/api/v2/mix/market/history-candles",
                     {"symbol": sym, "productType": "USDT-FUTURES", "granularity": f"{m}m" if m < 60 else "1H",
                      "startTime": s * 1000, "endTime": e * 1000, "limit": 200}, v) or {}).get("data") or []
            for k in d:
                out[int(k[0]) // 1000] = (fnum(k[4]), fnum(k[6]) if len(k) > 6 else 0)
    elif v == "gate":
        for s, e in windows(a, b, 1900 * iv):
            for k in get("https://api.gateio.ws/api/v4/futures/usdt/candlesticks",
                         {"contract": sym, "interval": f"{m}m" if m < 60 else "1h", "from": s, "to": e}, v) or []:
                if isinstance(k, dict):
                    out[int(k["t"])] = (fnum(k.get("c")), fnum(k.get("sum")) or 0)
    elif v == "mexc":
        for s, e in windows(a, b, 1900 * iv):
            x = (get(f"https://contract.mexc.com/api/v1/contract/kline/{sym}",
                     {"interval": f"Min{m}", "start": s, "end": e}, v) or {}).get("data") or {}
            for t, c, amt in zip(x.get("time") or [], x.get("close") or [], x.get("amount") or []):
                out[int(t)] = (fnum(c), fnum(amt) or 0)
    elif v == "kucoin":
        for s, e in windows(a, b, 480 * iv):
            for k in (get("https://api-futures.kucoin.com/api/v1/kline/query",
                          {"symbol": sym, "granularity": m, "from": s * 1000, "to": e * 1000}, v) or {}).get("data") or []:
                out[int(k[0]) // 1000] = (fnum(k[4]), fnum(k[6]) if len(k) > 6 else 0)
    time.sleep(0.12)
    return {t: x for t, x in out.items() if a - iv <= t < b and x[0]}


def funding(v, sym, a, b):
    """[(ts, rate)] settled in [a, b]; None when the venue gave nothing."""
    out = []
    if v == "bybit":
        for s, e in windows(a, b, 150 * 8 * H):
            r = (get("https://api.bybit.com/v5/market/funding/history",
                     {"category": "linear", "symbol": sym, "startTime": s * 1000, "endTime": e * 1000, "limit": 200},
                     v) or {}).get("result") or {}
            out += [(int(x["fundingRateTimestamp"]) // 1000, fnum(x["fundingRate"])) for x in r.get("list") or []]
    elif v == "binance":
        out = [(int(x["fundingTime"]) // 1000, fnum(x["fundingRate"])) for x in
               get("https://fapi.binance.com/fapi/v1/fundingRate", {"symbol": sym, "startTime": a * 1000,
                                                                    "endTime": b * 1000, "limit": 1000}, v) or []]
    elif v == "okx":
        after = b * 1000
        for _ in range(10):
            d = (get("https://www.okx.com/api/v5/public/funding-rate-history",
                     {"instId": sym, "after": after, "limit": 100}, v) or {}).get("data") or []
            out += [(int(x["fundingTime"]) // 1000, fnum(x.get("realizedRate") or x.get("fundingRate"))) for x in d]
            if not d or int(d[-1]["fundingTime"]) // 1000 <= a:
                break
            after = int(d[-1]["fundingTime"])
    elif v == "gate":
        out = [(int(x["t"]), fnum(x["r"])) for x in
               get("https://api.gateio.ws/api/v4/futures/usdt/funding_rate",
                   {"contract": sym, "from": a, "to": b, "limit": 1000}, v) or [] if isinstance(x, dict)]
    elif v == "mexc":
        for page in range(1, 30):
            d = ((get("https://contract.mexc.com/api/v1/contract/funding_rate/history",
                      {"symbol": sym, "page_num": page, "page_size": 100}, v) or {}).get("data") or {}).get("resultList") or []
            out += [(int(x["settleTime"]) // 1000, fnum(x["fundingRate"])) for x in d]
            if not d or min(int(x["settleTime"]) for x in d) // 1000 <= a:
                break
    elif v == "kucoin":
        out = [(int(x["timepoint"]) // 1000, fnum(x["fundingRate"])) for x in
               (get("https://api-futures.kucoin.com/api/v1/contract/funding-rates",
                    {"symbol": sym, "from": a * 1000, "to": b * 1000}, v) or {}).get("data") or []]
    elif v == "bitget":
        for page in range(1, 30):
            d = (get("https://api.bitget.com/api/v2/mix/market/history-fund-rate",
                     {"symbol": sym, "productType": "USDT-FUTURES", "pageSize": 100, "pageNo": page}, v) or {}).get("data") or []
            out += [(int(x["fundingTime"]) // 1000, fnum(x["fundingRate"])) for x in d]
            if not d or min(int(x["fundingTime"]) for x in d) // 1000 <= a:
                break
    time.sleep(0.12)
    out = sorted({(t, r) for t, r in out if a <= t <= b and r is not None})
    return out if out else None


def gt_pools(mint):
    d = get(f"{GT}/tokens/{mint}/pools", {"page": 1}, "gecko") or {}
    time.sleep(2.2)
    out = []
    for p in d.get("data") or []:
        at = p.get("attributes") or {}
        out.append({"pool": at.get("address"), "reserve": fnum(at.get("reserve_in_usd")) or 0,
                    "name": at.get("name"), "dex": ((p.get("relationships") or {}).get("dex") or {}).get("data", {}).get("id")})
    return sorted(out, key=lambda p: -p["reserve"])


def gt_bars(pool, mint, a, b):
    """{open_ts: (usd close of the mint, usd volume)} 5m bars in [a, b)."""
    out, before = {}, b
    for _ in range(int((b - a) / (1000 * M5)) + 2):
        d = get(f"{GT}/pools/{pool}/ohlcv/minute", {"aggregate": 5, "before_timestamp": before, "limit": 1000,
                                                     "currency": "usd", "token": mint}, "gecko") or {}
        time.sleep(2.2)
        rows = ((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        for ts, o, h, lo, c, vol in rows:
            out[int(ts)] = (fnum(c), fnum(vol) or 0)
        if not rows or min(int(r[0]) for r in rows) <= a:
            break
        before = min(int(r[0]) for r in rows)
    return {t: x for t, x in out.items() if a <= t < b and x[0]}


def first_traded(bars):
    traded = sorted(t for t, (c, v) in bars.items() if v and v > 0)
    return traded[0] if traded else (min(bars) if bars else None)


def stage_bars(a):
    ev = json.load(open(a.events))["events"]
    done = set()
    if a.resume and os.path.exists(a.out):
        for line in open(a.out):
            r = json.loads(line)
            done.add((r["venue"], r["symbol"]))
    now = int(time.time())
    pools_cache = {}
    with open(a.out, "a" if a.resume else "w") as f:
        for i, e in enumerate(ev):
            if (e["venue"], e["symbol"]) in done:
                continue
            if a.venues and e["venue"] not in a.venues.split(","):
                continue
            L = int(e["listed"])
            lo, hi = L - D, min(now, L + int(a.win_h * H))
            iv = M5
            pb = perp_bars(e["venue"], e["symbol"], lo, hi, M5)
            if not pb:  # venue keeps no 5m history this far back
                iv = H
                pb = perp_bars(e["venue"], e["symbol"], lo, hi, H)
            rec = dict(e, bar_s=iv)
            if not pb:
                rec["skip"] = "no perp bars"
            else:
                L2 = first_traded(pb)
                rec["listed_field"], rec["listed"] = L, L2
                hi = min(now, L2 + int(a.win_h * H))
                rec["perp"] = {str(t): x for t, x in pb.items() if L2 - 2 * H <= t < hi}
                rec["funding"] = funding(e["venue"], e["symbol"], L2, hi)
                if e["mint"] not in pools_cache:
                    pools_cache[e["mint"]] = gt_pools(e["mint"])
                pools = pools_cache[e["mint"]]
                best, best_vol = None, -1
                for p in pools[:a.pools]:
                    bars = gt_bars(p["pool"], e["mint"], L2 - 2 * H, hi)
                    vol = sum(v for t, (c, v) in bars.items() if t >= L2)
                    if bars and vol > best_vol:
                        best, best_vol = (p, bars), vol
                if not best:
                    rec["skip"] = "no dex bars (older than ~6 months, or no pool)"
                else:
                    rec["pool"], rec["dex"] = best[0], {str(t): x for t, x in best[1].items()}
                    ratios = []
                    for t, (c, v) in best[1].items():
                        p = pb.get(t - t % iv)
                        if p and c:
                            ratios.append(p[0] / e["mult"] / c)
                    rec["ratio_med"] = st.median(ratios) if ratios else None
                    if not ratios or not 0.5 <= rec["ratio_med"] <= 2:
                        rec["skip"] = "mismatch (perp vs DEX price ratio)"
            f.write(json.dumps(rec) + "\n")
            f.flush()
            print(f"{i + 1}/{len(ev)} {e['venue']:8} {e['symbol']:16} {time.strftime('%m-%d %H:%M', time.gmtime(L))}"
                  f" {'bar ' + str(iv // 60) + 'm':8} {rec.get('skip', 'ok')}", flush=True)
    print("done")


# ------------------------------------------------------------------ 3. report
def gap_series(rec):
    """[(close_ts, g, perp_close, dex_close, dex_vol)] from listing, perp bar closes, DEX close carried <= 30 min."""
    iv, mult, L = rec["bar_s"], rec["mult"], rec["listed"]
    dex = sorted((int(t) + M5, c, v) for t, (c, v) in rec["dex"].items())
    out, j, last = [], 0, None
    for t in sorted(int(x) for x in rec["perp"]):
        if t < L:
            continue
        ct = t + iv
        while j < len(dex) and dex[j][0] <= ct:
            last = dex[j]
            j += 1
        if last is None or ct - last[0] > 30 * 60:
            continue
        pc = rec["perp"][str(t)][0] / mult
        out.append((ct, pc / last[1] - 1, pc, last[1]))
    return out


def at(series, ts):
    best = None
    for x in series:
        if x[0] <= ts:
            best = x
        else:
            break
    return best[1] if best and ts - best[0] <= 2 * H else None


def collapse_h(series, below=0.01):
    if not series:
        return None
    k = max(range(len(series)), key=lambda i: series[i][1])
    if series[k][1] < below:
        return 0.0
    for x in series[k:]:
        if x[1] < below:
            return (x[0] - series[0][0]) / H
    return None


def impact(size, vol24, reserve):
    """One-way impact fraction at size USD (max of sqrt-of-volume and constant-product-on-reserve-now)."""
    i1 = 0.10 * math.sqrt(size / vol24) if vol24 and vol24 > 0 else 1.0
    i2 = size / (reserve / 2) if reserve and reserve > 0 else 0.0
    return max(i1, i2)


def simulate(series, fund, E, X, cap_h):
    """One trade per event: decide at a close, fill at the next close. -> dict or None."""
    if len(series) < 3:
        return None
    t0 = series[0][0]
    for k in range(len(series) - 1):
        if series[k][1] >= E:
            ent = series[k + 1]
            ex = None
            for m in range(k + 1, len(series) - 1):
                if series[m][1] <= X or series[m][0] - ent[0] >= cap_h * H:
                    ex = series[m + 1]
                    break
            if ex is None:
                ex = series[-1]
            if ex[0] <= ent[0]:
                return None
            fsum = sum(r for t, r in (fund or []) if ent[0] < t <= ex[0])
            gross = (ex[3] / ent[3] - 1) + (1 - ex[2] / ent[2])
            return {"entry_age_h": (ent[0] - t0) / H, "hold_h": (ex[0] - ent[0]) / H, "g_in": ent[1], "g_out": ex[1],
                    "gross": gross, "fund": fsum, "fund_known": fund is not None, "t": ent[0]}
    return None


def pct(x):
    return "     -" if x is None else f"{100 * x:+6.1f}"


def stage_report(a):
    recs = [json.loads(line) for line in open(a.bars)]
    skips = {}
    good = []
    for r in recs:
        if r.get("skip"):
            skips[r["skip"]] = skips.get(r["skip"], 0) + 1
            continue
        r["series"] = gap_series(r)
        if len(r["series"]) < 3:
            skips["too few overlapping bars"] = skips.get("too few overlapping bars", 0) + 1
            continue
        L = r["listed"]
        r["dex_v24"] = sum(v for t, (c, v) in r["dex"].items() if L <= int(t) < L + D)
        r["perp_v24"] = sum(v for t, (c, v) in r["perp"].items() if L <= int(t) < L + D)
        good.append(r)
    good.sort(key=lambda r: r["listed"])
    print(f"LISTING-DAY GAP (perp / Solana DEX - 1): {len(good)} events usable of {len(recs)}; skipped: "
          + ", ".join(f"{k} {v}" for k, v in sorted(skips.items(), key=lambda x: -x[1])))
    if not good:
        return
    span_d = max(1.0, (time.time() - good[0]["listed"]) / D) if a.span_days is None else a.span_days
    print(f"span {span_d:.0f} days ({time.strftime('%Y-%m-%d', time.gmtime(good[0]['listed']))} .. now)")

    # ---- part 1
    offs = ((5 * 60, "5m"), (H, "1h"), (6 * H, "6h"), (D, "24h"), (3 * D, "72h"))
    print("\nPART 1  gap % at time after listing; max24 = max gap in the first 24 h; coll_h = hours from listing until "
          "the gap is < 1% after its max (- = not within the window)")
    print(f"{'coin':12} {'venue':8} {'1st':3} {'listed UTC':16} {'bar':>4} " + " ".join(f"{n:>6}" for _, n in offs)
          + f" {'max24':>6} {'coll_h':>6} {'dexV24$k':>9} {'perpV24$k':>9} {'pool$k':>7}")
    groups = {}
    for r in good:
        s = r["series"]
        t0 = s[0][0]
        cells = [at(s, t0 + o - (r["bar_s"])) for o, _ in offs]
        m24 = max((x[1] for x in s if x[0] - t0 <= D), default=None)
        ch = collapse_h(s)
        r["m24"], r["coll"] = m24, ch
        if not a.quiet:
            print(f"{r['base'][:12]:12} {r['venue']:8} {'Y' if r['first'] else '-':3} "
                  f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(r['listed']))} {r['bar_s'] // 60:>3}m "
                  + " ".join(pct(c) for c in cells) + f" {pct(m24)} "
                  + (f"{ch:6.1f}" if ch is not None else "     -")
                  + f" {r['dex_v24'] / 1e3:9.0f} {r['perp_v24'] / 1e3:9.0f} {r['pool']['reserve'] / 1e3:7.0f}")
        for key in (("all", "all"), (r["venue"], "all"), ("all", "first" if r["first"] else "later")):
            g = groups.setdefault(key, {"cells": [[] for _ in offs], "m24": [], "coll": [], "n": 0})
            g["n"] += 1
            for i, c in enumerate(cells):
                if c is not None:
                    g["cells"][i].append(c)
            if m24 is not None:
                g["m24"].append(m24)
            if ch is not None:
                g["coll"].append(ch)
    print("\nby group: median gap % (and share of events with gap >= 2% at that time)")
    print(f"{'group':18} {'n':>4} " + " ".join(f"{n:>13}" for _, n in offs) + f" {'max24 med':>10} {'>=5%':>5} "
          f"{'coll_h med':>10}")
    for key in sorted(groups, key=lambda k: (k[0] != "all", k)):
        g = groups[key]
        cells = []
        for xs in g["cells"]:
            cells.append(f"{100 * st.median(xs):+6.1f} ({sum(x >= 0.02 for x in xs) / len(xs):3.0%})" if xs else " " * 13)
        m = g["m24"]
        print(f"{key[0] + '/' + key[1]:18} {g['n']:4} " + " ".join(f"{c:>13}" for c in cells)
              + f" {100 * st.median(m) if m else 0:+10.1f} {sum(x >= 0.05 for x in m) / max(len(m), 1):5.0%}"
              + (f" {st.median(g['coll']):10.1f}" if g["coll"] else " " * 11))

    # ---- part 2
    sizes = [float(x) for x in a.sizes.split(",")]
    print(f"\nPART 2  trade grid: enter when gap >= E (fill next bar), exit when gap <= X or at the hold cap; "
          f"one trade per event; fees DEX {a.dex_fee}%/side, perp {a.perp_fee}%/side + impact; funding to the short")
    print("net % = mean / median per trade at size (USD per leg); $/day = sum of net $ over all trades / span days; "
          "unfill = impact > 10% (not traded)")
    hdr = f"{'E%':>4} {'X%':>4} {'cap_h':>5} {'n':>4} {'hold_h':>6} {'g_in':>5} {'gross':>13} {'fund':>5}"
    for s in sizes:
        hdr += f" | {'$' + format(s, ',.0f'):>8} mean/med  win  $/day unfill"
    print(hdr)
    best_rows = []
    for E in [float(x) / 100 for x in a.entries.split(",")]:
        for X in [float(x) / 100 for x in a.exits.split(",")]:
            if X >= E:
                continue
            for cap in [float(x) for x in a.caps.split(",")]:
                trades = []
                for r in good:
                    t = simulate(r["series"], r.get("funding"), E, X, cap)
                    if t:
                        t["r"] = r
                        trades.append(t)
                if not trades:
                    continue
                gr = [t["gross"] for t in trades]
                line = (f"{100 * E:4.0f} {100 * X:4.1f} {cap:5.0f} {len(trades):4} "
                        f"{st.median([t['hold_h'] for t in trades]):6.1f} {100 * st.median([t['g_in'] for t in trades]):5.1f} "
                        f"{100 * st.mean(gr):+6.1f}/{100 * st.median(gr):+5.1f} {100 * st.mean([t['fund'] for t in trades]):+5.2f}")
                for s in sizes:
                    nets, unf = [], 0
                    for t in trades:
                        r = t["r"]
                        di = impact(s, r["dex_v24"], r["pool"]["reserve"])
                        pi = impact(s, r["perp_v24"], 0)
                        if di > 0.10 or pi > 0.10:
                            unf += 1
                            continue
                        cost = 2 * (a.dex_fee / 100 + di) + 2 * (a.perp_fee / 100 + pi)
                        t.setdefault("net", {})[s] = t["gross"] + t["fund"] - cost
                        nets.append(t["net"][s])
                    if nets:
                        line += (f" | {100 * st.mean(nets):+7.1f}/{100 * st.median(nets):+6.1f} {sum(n > 0 for n in nets) / len(nets):4.0%}"
                                 f" {sum(nets) * s / span_d:7.0f} {unf:4}")
                    else:
                        line += f" | {'-':>14} {'':4} {'':7} {unf:4}"
                print(line)
                best_rows.append((E, X, cap, trades))

    # halves + top trades for one reference rule
    ref = [r for r in best_rows if abs(r[0] - a.ref_e / 100) < 1e-9 and abs(r[1] - a.ref_x / 100) < 1e-9
           and r[2] == a.ref_cap]
    if ref:
        E, X, cap, trades = ref[0]
        s = sizes[min(1, len(sizes) - 1)]
        print(f"\nREFERENCE RULE E {100 * E:.0f}% X {100 * X:.1f}% cap {cap:.0f} h at ${s:,.0f}: halves by listing time, "
              f"venue, first/later")
        mid = good[len(good) // 2]["listed"]
        splits = {"half 1": lambda t: t["r"]["listed"] < mid, "half 2": lambda t: t["r"]["listed"] >= mid,
                  "first CEX perp": lambda t: t["r"]["first"], "later listing": lambda t: not t["r"]["first"]}
        for v in VENUES:
            splits[v] = (lambda vv: (lambda t: t["r"]["venue"] == vv))(v)
        for name, fn in splits.items():
            xs = [t["net"][s] for t in trades if fn(t) and s in t.get("net", {})]
            if xs:
                print(f"  {name:16} n {len(xs):4}  mean {100 * st.mean(xs):+6.1f}%  median {100 * st.median(xs):+6.1f}%"
                      f"  win {sum(x > 0 for x in xs) / len(xs):4.0%}  sum ${sum(xs) * s:,.0f}")
        print(f"\n  top 20 trades by gross (gap in -> out, hold, funding, net at ${s:,.0f}):")
        for t in sorted(trades, key=lambda t: -t["gross"])[:20]:
            r = t["r"]
            net = t.get("net", {}).get(s)
            print(f"  {r['base'][:10]:10} {r['venue']:8} {time.strftime('%Y-%m-%d %H:%M', time.gmtime(t['t']))} "
                  f"age {t['entry_age_h']:5.1f}h gap {100 * t['g_in']:+6.1f} -> {100 * t['g_out']:+6.1f}  hold "
                  f"{t['hold_h']:5.1f}h  gross {100 * t['gross']:+6.1f}  fund {100 * t['fund']:+5.2f}"
                  f"{'' if t['fund_known'] else '?'}  net {pct(net)}")
    print("\nnotes: perps listed and later delisted are missing (survivorship); DEX = GeckoTerminal 5m closes of the "
          "chosen pool (USD), perp = USDT; reserve is NOW, not at listing; '?' = no funding history from the venue.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="stage", required=True)
    e = sub.add_parser("events")
    e.add_argument("--days", type=int, default=175, help="listings in the last N days (GeckoTerminal free: ~180)")
    e.add_argument("--min-sol-share", type=float, default=0.5)
    e.add_argument("--out", default="ev.json")
    b = sub.add_parser("bars")
    b.add_argument("--events", default="ev.json")
    b.add_argument("--out", default="bars.jsonl")
    b.add_argument("--win-h", type=float, default=72)
    b.add_argument("--pools", type=int, default=3)
    b.add_argument("--venues", default="", help="comma list to limit (smoke test)")
    b.add_argument("--resume", action="store_true")
    r = sub.add_parser("report")
    r.add_argument("--bars", default="bars.jsonl")
    r.add_argument("--entries", default="2,3,5,10,20")
    r.add_argument("--exits", default="0.5,1,2")
    r.add_argument("--caps", default="24,72")
    r.add_argument("--sizes", default="1000,5000,25000,100000")
    r.add_argument("--dex-fee", type=float, default=0.3, help="%% per side (pool fee + route)")
    r.add_argument("--perp-fee", type=float, default=0.055, help="%% per side (taker)")
    r.add_argument("--ref-e", type=float, default=5)
    r.add_argument("--ref-x", type=float, default=1)
    r.add_argument("--ref-cap", type=float, default=72)
    r.add_argument("--span-days", type=float, default=None)
    r.add_argument("--quiet", action="store_true", help="no per-event rows")
    a = ap.parse_args()
    {"events": stage_events, "bars": stage_bars, "report": stage_report}[a.stage](a)


if __name__ == "__main__":
    main()
