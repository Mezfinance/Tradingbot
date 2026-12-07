"""CEX-DEX gap logger: Bybit spot books vs Jupiter quotes, for tokens that trade on both (research, read only).

Question: how often, and by how much, can you buy a token on Solana and sell it on Bybit (or the reverse) for a
profit after fees, at real sizes? Non-atomic (you hold inventory on both sides), so this only measures the gap.

Stdlib only. No orders, no keys needed. Jupiter: the paid api.jup.ag when JUPITER_API_KEY is in the env
(--rps 8), else the free lite-api (5 requests / 10 s, --rps 0.45). Bybit public market data (blocked from US IPs:
run it from a non-US region, e.g. syd).

    python gaplog.py --hours 24 --sizes 1000,5000 --out gaps.jsonl > gaps.log 2>&1 &
    python gaplog.py --summarize gaps.jsonl

Per round and token, for each size S (USD):
  A = buy on Solana (Jupiter USDC -> token for S USDC), sell those tokens into Bybit bids, minus taker fee
  B = buy on Bybit (walk asks with S USDT, minus taker fee), sell the tokens on Jupiter for USDC
  gap = proceeds / S - 1. USDC and USDT are treated as 1:1. Not priced: Solana tx fees (~$0.01), inventory /
  rebalancing (withdrawals), Bybit VIP fee cuts, and the seconds between the Jupiter quote and the Bybit book
  (`dt` is logged; a gap that persists over two rounds is the more trustworthy count).
Universe: Bybit USDT spot pairs with >= --min-turnover 24 h turnover whose base symbol matches a Jupiter token
(verified preferred, highest liquidity) priced within --max-dev of the Bybit mid; top --max-tokens by Jupiter
liquidity. The map is written to <out>.map.json (edit / rerun with --map to pin it).
"""
import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict

BYBIT = "https://api.bybit.com/v5/market"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
STABLES = {"USDT", "USDC", "DAI", "USDE", "FDUSD", "PYUSD", "USD1", "TUSD", "BUSD", "USDD", "EURC", "USDS"}
UA = {"User-Agent": "gaplog-research"}
# Report groups (by Bybit base symbol, a heuristic list): a gap on a bridged coin is mostly a bridge premium
# (closing it means bridging), tokenized stocks gap when US markets are shut; everything else = Solana-native.
STOCKS = {"NVDAX", "TSLAX", "CRCLX", "HOODX", "COINX", "SPCXX", "AAPLX", "METAX", "GOOGLX", "AMZNX", "MSTRX",
          "SPYX", "QQQX", "MSFTX", "NFLXX", "GMEX", "AMDX", "PLTRX"}
BRIDGED = {"BTC", "WBTC", "CBBTC", "ETH", "WETH", "DOGE", "AVAX", "LINK", "UNI", "ARB", "INJ", "PEPE", "STRK",
           "HYPE", "VIRTUAL", "ONDO", "FLUID", "SPX", "AAVE", "LDO", "SHIB", "XRP", "SUI", "APT", "TON", "BNB",
           "OP", "POL", "MATIC", "TIA", "SEI", "WLD", "ENA", "MON", "LTC", "BCH", "ADA", "DOT", "NEAR", "ATOM"}


def group_of(sym):
    base = sym[:-4] if sym.endswith("USDT") else sym
    if base in STOCKS:
        return "stock"
    if base in BRIDGED:
        return "bridged"
    return "native"


class Http:
    def __init__(self, jup_rps):
        self.key = os.environ.get("JUPITER_API_KEY") or None
        self.jup = "https://api.jup.ag" if self.key else "https://lite-api.jup.ag"
        self.interval = 1.0 / jup_rps
        self._last = 0.0
        self.jup_calls = self.jup_errors = 0

    def get(self, url, headers=None, timeout=15):
        req = urllib.request.Request(url, headers={**UA, **(headers or {})})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())

    def jget(self, path, params):
        for i in range(3):
            d = self._last + self.interval - time.monotonic()
            if d > 0:
                time.sleep(d)
            self._last = time.monotonic()
            self.jup_calls += 1
            try:
                return self.get(self.jup + path + "?" + urllib.parse.urlencode(params),
                                {"x-api-key": self.key} if self.key else None)
            except urllib.error.HTTPError as e:
                self.jup_errors += 1
                if e.code == 429:
                    time.sleep(2 * (i + 1))
                    continue
                return None
            except Exception:  # noqa: network blips
                self.jup_errors += 1
                time.sleep(1)
        return None

    def bybit(self, path, params):
        out = self.get(BYBIT + path + "?" + urllib.parse.urlencode(params))
        if out.get("retCode") != 0:
            raise RuntimeError("bybit %s: %s" % (path, out.get("retMsg")))
        return out["result"]


# ---------------------------------------------------------------- maths

def walk(levels, usd=None, qty=None):
    """Walk book levels [(price, size), ...] best first. usd -> tokens bought (asks); qty -> USD received (bids).
    Returns None when the book is too thin."""
    if usd is not None:
        left, got = usd, 0.0
        for p, s in levels:
            take = min(left, p * s)
            got += take / p
            left -= take
            if left <= 1e-9:
                return got
        return None
    left, got = qty, 0.0
    for p, s in levels:
        take = min(left, s)
        got += take * p
        left -= take
        if left <= 1e-12:
            return got
    return None


def gaps_for(size, jup_buy_tokens, jup_sell_usdc_fn, bids, asks, fee):
    """jup_buy_tokens: tokens Jupiter gives for `size` USDC. jup_sell_usdc_fn(tokens) -> USDC from Jupiter."""
    a = b = None
    if jup_buy_tokens:
        usd = walk(bids, qty=jup_buy_tokens)
        if usd is not None:
            a = usd * (1 - fee) / size - 1
    tok = walk(asks, usd=size)
    if tok is not None:
        tok *= (1 - fee)
        out = jup_sell_usdc_fn(tok)
        if out is not None:
            b = out / size - 1
    return a, b


# ---------------------------------------------------------------- universe

def build_map(http, min_turnover, max_dev, max_tokens, min_liq, max_search=250):
    inst = {x["symbol"]: x for x in http.bybit("/instruments-info", {"category": "spot"})["list"]
            if x.get("quoteCoin") == "USDT" and x.get("status") == "Trading"}
    tick = {x["symbol"]: x for x in http.bybit("/tickers", {"category": "spot"})["list"]}
    out, shown = [], 0
    order = sorted(inst, key=lambda k: -float((tick.get(k) or {}).get("turnover24h") or 0))[:max_search]
    for sym in order:
        x = inst[sym]
        base = x["baseCoin"]
        t = tick.get(sym)
        if base.upper() in STABLES or not t:
            continue
        try:
            bid, ask, turn = float(t["bid1Price"]), float(t["ask1Price"]), float(t.get("turnover24h") or 0)
        except (TypeError, ValueError, KeyError):
            continue
        if turn < min_turnover or bid <= 0 or ask <= 0:
            continue
        mid = (bid + ask) / 2
        res = http.jget("/tokens/v2/search", {"query": base}) or []
        if shown < 2:  # show the response shape once or twice, for debugging the map
            shown += 1
            print("search %s -> %d results; first keys: %s" % (
                base, len(res) if isinstance(res, list) else -1,
                sorted(res[0].keys())[:20] if isinstance(res, list) and res else res), flush=True)
        if not isinstance(res, list):
            continue
        cands = [r for r in res if str(r.get("symbol", "")).upper() == base.upper() and r.get("usdPrice")]
        cands = [r for r in cands if abs(float(r["usdPrice"]) / mid - 1) <= max_dev
                 and float(r.get("liquidity") or 0) >= min_liq]
        if not cands:
            continue
        best = max(cands, key=lambda r: (bool(r.get("isVerified")), float(r.get("liquidity") or 0)))
        out.append({"sym": sym, "base": base, "mint": best["id"], "dec": int(best["decimals"]),
                    "liq": float(best.get("liquidity") or 0), "turnover": turn, "verified": bool(best.get("isVerified"))})
    out.sort(key=lambda r: -r["liq"])
    return out[:max_tokens]


# ---------------------------------------------------------------- loop

def quote(http, in_mint, out_mint, raw):
    q = http.jget("/swap/v1/quote", {"inputMint": in_mint, "outputMint": out_mint, "amount": int(raw),
                                      "slippageBps": 50})
    if not q or "outAmount" not in q:
        return None
    return int(q["outAmount"])


def one_round(http, tokens, sizes, fee, f):
    n = 0
    for tk in tokens:
        t0 = time.time()
        buys = {}
        for s in sizes:
            raw = quote(http, USDC, tk["mint"], s * 1e6)
            buys[s] = None if raw is None else raw / 10 ** tk["dec"]
        try:
            ob = http.bybit("/orderbook", {"category": "spot", "symbol": tk["sym"], "limit": 200})
        except Exception as e:  # noqa
            print("bybit book %s failed: %s" % (tk["sym"], e), flush=True)
            continue
        t1 = time.time()
        bids = [(float(p), float(q)) for p, q in ob.get("b", [])]
        asks = [(float(p), float(q)) for p, q in ob.get("a", [])]
        if not bids or not asks:
            continue

        def sell(tokens, tk=tk):
            raw = quote(http, tk["mint"], USDC, tokens * 10 ** tk["dec"])
            return None if raw is None else raw / 1e6

        row = {"t": round(t1, 1), "sym": tk["sym"], "mid": (bids[0][0] + asks[0][0]) / 2,
               "spread_bps": (asks[0][0] / bids[0][0] - 1) * 1e4, "g": {}}
        for s in sizes:
            a, b = gaps_for(s, buys[s], sell, bids, asks, fee)
            row["g"][str(s)] = [None if a is None else round(a, 6), None if b is None else round(b, 6)]
        row["dt"] = round(time.time() - t0, 2)
        f.write(json.dumps(row) + "\n")
        n += 1
    f.flush()
    return n


# ---------------------------------------------------------------- report

def summarize(path, thr_list=(0.0, 0.002, 0.005), out=sys.stdout):
    rows = [json.loads(l) for l in open(path)]
    if not rows:
        print("no rows", file=out)
        return
    p = lambda *a: print(*a, file=out)
    t0, t1 = min(r["t"] for r in rows), max(r["t"] for r in rows)
    hours = max((t1 - t0) / 3600, 1e-9)
    sizes = sorted({s for r in rows for s in r["g"]}, key=float)
    by = defaultdict(list)
    for r in rows:
        by[r["sym"]].append(r)
    p("=== CEX-DEX gaps (Bybit spot vs Jupiter): %d rows, %d tokens, %.1f h, %s .. %s UTC ===" % (
        len(rows), len(by), hours, time.strftime("%m-%d %H:%M", time.gmtime(t0)), time.strftime("%m-%d %H:%M", time.gmtime(t1))))
    p("gap = net after Bybit taker fee; A = buy Solana/sell Bybit, B = buy Bybit/sell Solana. 'persist' = gap > thr in "
      "this AND the previous round for the token. $/day = one trade per persisting episode at that size (upper-ish bound).")
    tot_day = defaultdict(float)
    grp_day = defaultdict(float)
    for s in sizes:
        p("\n-- size $%s" % s)
        p("  %-14s %-7s %5s %7s %7s | %6s %6s %6s | %8s %8s | %9s" % ("token", "group", "rnds", "medA%", "medB%", ">0%", ">.2%", ">.5%",
                                                                   "episodes", "meanGap%", "$/day"))
        lines = []
        for sym, rs in by.items():
            rs.sort(key=lambda r: r["t"])
            best = []
            for r in rs:
                a, b = r["g"].get(s, [None, None])
                vals = [v for v in (a, b) if v is not None]
                best.append(max(vals) if vals else None)
            got = [x for x in best if x is not None]
            if not got:
                continue
            A = [r["g"][s][0] for r in rs if r["g"].get(s) and r["g"][s][0] is not None]
            B = [r["g"][s][1] for r in rs if r["g"].get(s) and r["g"][s][1] is not None]
            share = [100 * sum(1 for x in got if x > th) / len(got) for th in thr_list]
            # persisting episodes above 0.2%: count streak starts where two consecutive rounds exceed it
            th, eps, gains, prev, in_ep = 0.002, 0, [], None, False
            for x in best:
                ok = x is not None and x > th
                if ok and prev is not None and prev > th and not in_ep:
                    eps += 1
                    gains.append(x)
                    in_ep = True
                if not ok:
                    in_ep = False
                prev = x
            day = (sum(gains) * float(s)) / hours * 24
            tot_day[s] += day
            grp_day[(s, group_of(sym))] += day
            lines.append((day, "  %-14s %-7s %5d %7.3f %7.3f | %6.1f %6.1f %6.1f | %8d %8.3f | %9.0f" % (
                sym[:14], group_of(sym), len(got), 100 * statistics.median(A) if A else float("nan"),
                100 * statistics.median(B) if B else float("nan"), share[0], share[1], share[2], eps,
                100 * statistics.mean(gains) if gains else 0.0, day)))
        for _, ln in sorted(lines, key=lambda x: -x[0])[:40]:
            p(ln)
        p("  TOTAL $/day at $%s (persisting episodes > 0.2%%): %.0f  [native %.0f, bridged %.0f, stock %.0f]" % (
            s, tot_day[s], grp_day[(s, "native")], grp_day[(s, "bridged")], grp_day[(s, "stock")]))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--sizes", default="1000,5000")
    ap.add_argument("--fee", type=float, default=0.001, help="Bybit spot taker fee (0.1%% base tier)")
    ap.add_argument("--rps", type=float, default=0, help="Jupiter requests/s (default 8 paid, 0.45 free)")
    ap.add_argument("--min-turnover", type=float, default=300_000)
    ap.add_argument("--min-liq", type=float, default=100_000, help="min Jupiter-reported liquidity (USD)")
    ap.add_argument("--max-dev", type=float, default=0.03)
    ap.add_argument("--max-tokens", type=int, default=40)
    ap.add_argument("--max-search", type=int, default=250, help="Bybit pairs (by turnover) looked up on Jupiter")
    ap.add_argument("--map", help="pinned token map json (skip discovery)")
    ap.add_argument("--out", default="gaps.jsonl")
    ap.add_argument("--summarize", metavar="JSONL")
    a = ap.parse_args(argv)
    if a.summarize:
        summarize(a.summarize)
        return 0
    rps = a.rps or (8.0 if os.environ.get("JUPITER_API_KEY") else 0.45)
    http = Http(rps)
    print("jupiter: %s at %.2f req/s" % ("paid" if http.key else "FREE lite-api", rps), flush=True)
    sizes = [int(x) for x in a.sizes.split(",")]
    if a.map:
        tokens = json.load(open(a.map))
    else:
        tokens = build_map(http, a.min_turnover, a.max_dev, a.max_tokens, a.min_liq, a.max_search)
        json.dump(tokens, open(a.out + ".map.json", "w"), indent=1)
    print("tokens %d: %s" % (len(tokens), " ".join(t["base"] for t in tokens)), flush=True)
    if not tokens:
        return 1
    end, k = time.time() + a.hours * 3600, 0
    with open(a.out, "a") as f:
        while time.time() < end:
            t0 = time.time()
            n = one_round(http, tokens, sizes, a.fee, f)
            k += 1
            print("round %d: %d rows in %.0fs, jupiter calls %d errors %d" % (
                k, n, time.time() - t0, http.jup_calls, http.jup_errors), flush=True)
    summarize(a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
