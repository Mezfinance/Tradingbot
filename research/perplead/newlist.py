"""Newly listed perps on Solana memes: does on-chain volume rival the perp in the first hours and days?

Read only, public endpoints, stdlib only (runs on macOS python3.9 too). Every venue fails soft.
    python3 research/perplead/newlist.py --days 120 --out newlist.json > newlist.out

1. Lists every USDT perp on Binance, Bybit, OKX and Hyperliquid with its listing time (Binance onboardDate,
   Bybit launchTime, OKX listTime, Hyperliquid first daily candle), keeps the bases first listed in the last
   --days days.
2. DexScreener search per base: is the token's DEX volume mainly on Solana? Keeps the Solana ones (mint = the
   Solana base token with most liquidity), with all its Solana pools.
3. Per Solana candidate and venue: hourly perp volume from the first candle for --win-h hours (Binance/Bybit/OKX
   klines, Hyperliquid candleSnapshot); GeckoTerminal hourly OHLCV of the top --pools pools over the same span.
   dex/perp volume ratio over [0,4h), [4,24h), [1,3d), [3,7d) after the FIRST perp listing, and now (24 h).
4. Listing-event path: DEX price (top pool, hourly close) around each venue's listing hour: -24h..0 (run-up,
   includes the announcement), 0..+1h, +4h, +24h, +72h, +7d.

The output json has a universe.json-compatible "coins" map (mint, perps per venue with symbol/mult/depth, pools),
so fetch_dex.py / fetch_perp.py / study.py run on it with --universe newlist.json. Depth is a snapshot NOW,
not at listing.
"""
import argparse
import json
import statistics as st
import sys
import time

from universe import book_stats, dex_pools, get

PREFIXES = (("1000000", 1_000_000), ("100000", 100_000), ("10000", 10_000), ("1000", 1000), ("k", 1000))
WINDOWS = ((0, 4), (4, 24), (24, 72), (72, 168))  # hours after the first listing
EVENT_OFFS = (-24, 1, 4, 24, 72, 168)  # hours vs a venue's listing hour
GT = "https://api.geckoterminal.com/api/v2/networks/solana/pools/"
HOUR = 3600


def base_of(name):
    for p, m in PREFIXES:
        rest = name[len(p):]
        if name.startswith(p) and rest and rest[0].isalpha() and rest.upper() == rest:
            return rest, m
    return name, 1


# ---------- 1. listings ----------
def binance_list():
    info = get("https://fapi.binance.com/fapi/v1/exchangeInfo") or {}
    tick = {t["symbol"]: t for t in (get("https://fapi.binance.com/fapi/v1/ticker/24hr") or [])}
    out = []
    for s in info.get("symbols", []):
        if s.get("quoteAsset") != "USDT" or s.get("contractType") != "PERPETUAL" or s.get("status") != "TRADING":
            continue
        base, mult = base_of(s["baseAsset"])
        out.append({"venue": "binance", "symbol": s["symbol"], "base": base, "mult": mult,
                    "listed": int(s.get("onboardDate") or 0) // 1000,
                    "vol24": float(tick.get(s["symbol"], {}).get("quoteVolume") or 0)})
    return out


def bybit_list():
    out, cursor = [], ""
    tick = {t["symbol"]: t for t in ((get("https://api.bybit.com/v5/market/tickers?category=linear") or {})
                                     .get("result", {}).get("list", []))}
    for _ in range(10):
        r = (get("https://api.bybit.com/v5/market/instruments-info?category=linear&limit=1000"
                 + (f"&cursor={cursor}" if cursor else "")) or {}).get("result", {})
        for s in r.get("list", []):
            if s.get("quoteCoin") != "USDT" or s.get("contractType") != "LinearPerpetual" or s.get("status") != "Trading":
                continue
            base, mult = base_of(s["baseCoin"])
            t = tick.get(s["symbol"], {})
            out.append({"venue": "bybit", "symbol": s["symbol"], "base": base, "mult": mult,
                        "listed": int(s.get("launchTime") or 0) // 1000, "vol24": float(t.get("turnover24h") or 0),
                        "oi_usd": float(t.get("openInterestValue") or 0)})
        cursor = r.get("nextPageCursor")
        if not cursor:
            break
    return out


def okx_list():
    inst = (get("https://www.okx.com/api/v5/public/instruments?instType=SWAP") or {}).get("data", [])
    tick = {t["instId"]: t for t in ((get("https://www.okx.com/api/v5/market/tickers?instType=SWAP") or {})
                                     .get("data", []))}
    out = []
    for s in inst:
        if s.get("settleCcy") != "USDT" or s.get("state") != "live" or not s.get("instId", "").endswith("-USDT-SWAP"):
            continue
        base, mult = base_of(s["instId"].split("-")[0])
        t = tick.get(s["instId"], {})
        out.append({"venue": "okx", "symbol": s["instId"], "base": base, "mult": mult,
                    "listed": int(s.get("listTime") or 0) // 1000,
                    "vol24": float(t.get("volCcy24h") or 0) * float(t.get("last") or 0)})
    return out


def hl_candles(coin, interval, start, end):
    r = get("https://api.hyperliquid.xyz/info", {"type": "candleSnapshot",
                                                   "req": {"coin": coin, "interval": interval,
                                                           "startTime": int(start * 1000), "endTime": int(end * 1000)}})
    time.sleep(1.1)  # candleSnapshot weighs ~20 of 1200/min
    return r or []


def hl_list(skip_bases, since):
    meta = get("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"})
    if not meta:
        return []
    out, now = [], time.time()
    for asset, ctx in zip(meta[0]["universe"], meta[1]):
        if asset.get("isDelisted"):
            continue
        base, mult = base_of(asset["name"])
        if base in skip_bases:  # already on Binance/Bybit/OKX before the window: not new anyway
            continue
        days = hl_candles(asset["name"], "1d", now - 400 * 86400, now)
        if not days:
            continue
        listed = int(days[0]["t"]) // 1000
        px = float(ctx.get("markPx") or 0)
        out.append({"venue": "hyperliquid", "symbol": asset["name"], "base": base, "mult": mult, "listed": listed,
                    "vol24": float(ctx.get("dayNtlVlm") or 0), "oi_usd": float(ctx.get("openInterest") or 0) * px})
    return out


# ---------- 2. Solana check ----------
def solana_token(base):
    """(mint, solana 24h dex vol, all-chain 24h dex vol, main chain) for the base symbol, or None."""
    r = get(f"https://api.dexscreener.com/latest/dex/search?q={base}") or {}
    by_chain, best = {}, None
    for p in r.get("pairs") or []:
        bt = p.get("baseToken") or {}
        if (bt.get("symbol") or "").upper() != base.upper():
            continue
        vol = float((p.get("volume") or {}).get("h24") or 0)
        by_chain[p.get("chainId")] = by_chain.get(p.get("chainId"), 0) + vol
        liq = float((p.get("liquidity") or {}).get("usd") or 0)
        if p.get("chainId") == "solana" and (best is None or liq > best[1]):
            best = (bt.get("address"), liq)
    if not by_chain:
        return None
    main = max(by_chain, key=by_chain.get)
    return {"mint": best[0] if best else None, "sol_vol": by_chain.get("solana", 0),
            "all_vol": sum(by_chain.values()), "main_chain": main}


# ---------- 3. hourly volume ----------
def perp_hourly(v, t0, t1):
    """{hour_ts: (quote volume USD, close)} for one venue listing between t0 and t1."""
    sym, out = v["symbol"], {}
    if v["venue"] == "binance":
        for k in get(f"https://fapi.binance.com/fapi/v1/klines?symbol={sym}&interval=1h"
                     f"&startTime={int(t0 * 1000)}&endTime={int(t1 * 1000)}&limit=1000") or []:
            out[int(k[0]) // 1000] = (float(k[7]), float(k[4]) / v["mult"])
    elif v["venue"] == "bybit":
        r = (get(f"https://api.bybit.com/v5/market/kline?category=linear&symbol={sym}&interval=60"
                 f"&start={int(t0 * 1000)}&end={int(t1 * 1000)}&limit=1000") or {}).get("result", {})
        for k in r.get("list", []):
            out[int(k[0]) // 1000] = (float(k[6]), float(k[4]) / v["mult"])
    elif v["venue"] == "okx":
        after = int(t1 * 1000)
        for _ in range(3):  # 100 bars a call, newest first
            d = (get(f"https://www.okx.com/api/v5/market/history-candles?instId={sym}&bar=1H&after={after}"
                     f"&limit=100") or {}).get("data", [])
            for k in d:
                if int(k[0]) >= t0 * 1000:
                    out[int(k[0]) // 1000] = (float(k[7]), float(k[4]) / v["mult"])
            if not d or int(d[-1][0]) < t0 * 1000:
                break
            after = int(d[-1][0])
            time.sleep(0.2)
    elif v["venue"] == "hyperliquid":
        for k in hl_candles(sym, "1h", t0, t1):
            out[int(k["t"]) // 1000] = (float(k["v"]) * float(k["c"]), float(k["c"]) / v["mult"])
    time.sleep(0.15)
    return out


class Gecko:
    """GeckoTerminal hourly OHLCV per pool (30 calls/min free), cached by (pool, before)."""

    def __init__(self):
        self.cache = {}

    def hourly(self, pool, t0, t1):
        """{hour_ts: (usd volume, usd close)} covering [t0, t1) (one or more 1000-bar calls)."""
        out, before = {}, int(t1)
        for _ in range(3):
            key = (pool, before)
            if key not in self.cache:
                r = get(f"{GT}{pool}/ohlcv/hour?aggregate=1&limit=1000&currency=usd&before_timestamp={before}")
                self.cache[key] = (((r or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
                time.sleep(2.2)
            rows = self.cache[key]
            for ts, o, h, lo, c, vol in rows:
                out[int(ts)] = (float(vol), float(c))
            if not rows or min(int(r[0]) for r in rows) <= t0:
                break
            before = min(int(r[0]) for r in rows)
        return out


def window_sum(hourly, t0, lo_h, hi_h):
    return sum(v[0] for ts, v in hourly.items() if t0 + lo_h * HOUR <= ts < t0 + hi_h * HOUR)


def px_at(hourly, ts):
    """Close of the last DEX bar at or before ts (within 3 h)."""
    best = None
    for t in hourly:
        if ts - 3 * HOUR <= t <= ts and (best is None or t > best):
            best = t
    return hourly[best][1] if best is not None else None


def fmt_ratio(d, p):
    return f"{d / p:7.2f}" if p > 0 else "     - "


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=120, help="first perp listing within this many days")
    ap.add_argument("--win-h", type=int, default=168, help="hours after listing to read volume for")
    ap.add_argument("--pools", type=int, default=3, help="top Solana pools by 24 h volume per coin")
    ap.add_argument("--min-sol-share", type=float, default=0.5, help="Solana share of all-chain DEX volume")
    ap.add_argument("--out", default="newlist.json")
    a = ap.parse_args()
    now = time.time()
    since = now - a.days * 86400

    print("reading listings ...", file=sys.stderr)
    rows = binance_list() + bybit_list() + okx_list()
    old = {r["base"] for r in rows if 0 < r["listed"] < since}
    rows += hl_list(old, since)  # returns old HL listings too, so a coin HL had long ago is not "new"
    old |= {r["base"] for r in rows if 0 < r["listed"] < since}
    bases = {}
    for r in rows:
        bases.setdefault(r["base"], []).append(r)
    new = {b: vs for b, vs in bases.items() if b not in old and min(v["listed"] for v in vs) >= since}
    print(f"{len(new)} bases first listed since {time.strftime('%Y-%m-%d', time.gmtime(since))}", file=sys.stderr)

    gecko, res, skipped = Gecko(), {}, []
    for base in sorted(new, key=lambda b: min(v["listed"] for v in new[b])):
        vs = sorted(new[base], key=lambda v: v["listed"])
        tok = solana_token(base)
        time.sleep(0.3)
        if not tok or not tok["mint"] or tok["sol_vol"] < a.min_sol_share * tok["all_vol"]:
            skipped.append((base, tok["main_chain"] if tok else "no dex"))
            continue
        print(f"candidate {base} ({tok['mint']}) ...", file=sys.stderr)
        pools = dex_pools(tok["mint"])
        t0 = vs[0]["listed"] - vs[0]["listed"] % HOUR
        t_end = min(now, t0 + a.win_h * HOUR)
        perp_h = {}
        for v in vs:
            v["hourly"] = perp_hourly(v, v["listed"] - 2 * HOUR, max(t_end, v["listed"] + 8 * 86400))
            for ts, (vol, _) in v["hourly"].items():
                perp_h[ts] = (perp_h.get(ts, (0, 0))[0] + vol, 0)
            traded = [ts for ts, (vol, _) in v["hourly"].items() if vol > 0]
            if traded:  # the first traded hour beats the venue's listing field (pre-announced onboard dates)
                v["listed"] = max(v["listed"] - v["listed"] % HOUR, min(traded))
        t0 = min(v["listed"] for v in vs)
        t0 -= t0 % HOUR
        dex_h, top_h = {}, {}
        for i, p in enumerate(pools[:a.pools]):
            lo = min(v["listed"] for v in vs) - 2 * 86400
            hi = max(max(v["listed"] for v in vs) + 8 * 86400, t_end)
            h = gecko.hourly(p["pool"], lo, min(hi, now))
            if i == 0:
                top_h = h
            for ts, (vol, c) in h.items():
                dex_h[ts] = (dex_h.get(ts, (0, 0))[0] + vol, c)
        wins = []
        for lo_h, hi_h in WINDOWS:
            done = t0 + hi_h * HOUR <= now
            wins.append((window_sum(dex_h, t0, lo_h, hi_h), window_sum(perp_h, t0, lo_h, hi_h), done))
        events = []
        for v in vs:
            lt = v["listed"] - v["listed"] % HOUR
            p0 = px_at(top_h, lt)
            ev = {"venue": v["venue"], "listed": lt, "p0": p0}
            for o in EVENT_OFFS:
                p = px_at(top_h, lt + o * HOUR) if lt + o * HOUR <= now else None
                ev[o] = (p0 / p - 1) * 100 if o < 0 and p and p0 else (p / p0 - 1) * 100 if p and p0 else None
            events.append(ev)
        perps = {}
        for v in vs:
            if v["venue"] in ("binance", "bybit"):  # depth now, for study.py's impact cost
                rec = {"symbol": v["symbol"], "mult": v["mult"], "vol24": round(v["vol24"])}
                if v["venue"] == "binance":
                    d = get(f"https://fapi.binance.com/fapi/v1/depth?symbol={v['symbol']}&limit=1000") or {}
                    rec.update(book_stats([(float(p), float(q)) for p, q in d.get("bids", [])],
                                          [(float(p), float(q)) for p, q in d.get("asks", [])]) or {})
                else:
                    d = (get(f"https://api.bybit.com/v5/market/orderbook?category=linear&symbol={v['symbol']}"
                             f"&limit=500") or {}).get("result", {})
                    rec.update(book_stats([(float(p), float(q)) for p, q in d.get("b", [])],
                                          [(float(p), float(q)) for p, q in d.get("a", [])]) or {})
                perps[v["venue"]] = rec
            else:
                perps[v["venue"]] = {"symbol": v["symbol"], "mult": v["mult"], "vol24": round(v["vol24"])}
        res[base] = {"mint": tok["mint"], "perps": perps, "pools": pools, "first_listed": t0,
                     "listings": [{k: v[k] for k in ("venue", "symbol", "listed", "vol24")} for v in vs],
                     "windows": [{"h": f"{lo}-{hi}", "dex": round(d), "perp": round(p), "complete": c}
                                 for (lo, hi), (d, p, c) in zip(WINDOWS, wins)],
                     "dex24_now": sum(p["vol24"] for p in pools), "perp24_now": sum(v["vol24"] for v in vs),
                     "events": events}

    with open(a.out, "w") as f:
        json.dump({"ts": now, "days": a.days, "coins": res, "skipped": skipped}, f, indent=1)

    print(f"NEW PERPS ON SOLANA TOKENS, first listed in the last {a.days} days: {len(res)} "
          f"(skipped {len(skipped)} non-Solana / no DEX)")
    print("dex/perp = Solana DEX volume (top pools, GeckoTerminal) / all perp volume (venues listed), "
          "by hours after the FIRST perp listing; * = window not finished yet")
    print(f"{'coin':10} {'first listed':16} {'venues':22} {'0-4h':>8} {'4-24h':>8} {'1-3d':>8} {'3-7d':>8} "
          f"{'now24':>8} {'dex24$M':>8} {'perp24$M':>9}")
    order = sorted(res, key=lambda b: -(res[b]["windows"][0]["dex"] / res[b]["windows"][0]["perp"]
                                        if res[b]["windows"][0]["perp"] else 0))
    for b in order:
        r = res[b]
        cells = "".join(f" {fmt_ratio(w['dex'], w['perp'])}{'*' if not w['complete'] else ' '}" for w in r["windows"])
        ven = ",".join(f"{l['venue'][:3]}" for l in r["listings"])
        print(f"{b:10} {time.strftime('%Y-%m-%d %H:%M', time.gmtime(r['first_listed']))} {ven:22}{cells}"
              f" {fmt_ratio(r['dex24_now'], r['perp24_now'])} {r['dex24_now']/1e6:8.2f} {r['perp24_now']/1e6:9.2f}")

    print("\nLISTING EVENTS: top-pool DEX price change, % (-24h = run-up INTO the listing hour, incl. the announcement;"
          " others from the listing hour)")
    print(f"{'coin':10} {'venue':12} {'listed':16} " + " ".join(f"{('%+dh' % o):>7}" for o in EVENT_OFFS))
    agg = {}
    for b in order:
        for ev in res[b]["events"]:
            cells = " ".join(f"{ev[o]:7.1f}" if ev[o] is not None else "      -" for o in EVENT_OFFS)
            print(f"{b:10} {ev['venue']:12} {time.strftime('%Y-%m-%d %H:%M', time.gmtime(ev['listed']))} {cells}")
            for o in EVENT_OFFS:
                if ev[o] is not None:
                    agg.setdefault((ev["venue"], o), []).append(ev[o])
                    agg.setdefault(("all", o), []).append(ev[o])
    print("\nby venue: mean / median % (n)")
    for venue in ("all", "binance", "bybit", "okx", "hyperliquid"):
        cells = []
        for o in EVENT_OFFS:
            xs = agg.get((venue, o), [])
            cells.append(f"{st.mean(xs):+6.1f}/{st.median(xs):+6.1f} ({len(xs)})" if xs else " " * 20)
        print(f"{venue:12} " + " | ".join(f"{('%+dh' % o)} {c}" for o, c in zip(EVENT_OFFS, cells)))
    print(f"\nskipped (main chain): " + ", ".join(f"{b}:{c}" for b, c in skipped[:200]))
    print(f"\nwrote {a.out}")


if __name__ == "__main__":
    main()
