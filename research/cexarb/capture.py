"""Cross-venue CEX arbitrage, step 1: live top-of-book capture across venues (research, read only, no keys).

Question (Jerome, 12-07): is there money in the same coin's price gaps between exchanges? Three cases:
  spot-spot, pre-funded   buy on A at the ask, sell on B at the bid, inventory held on both (no transfer per trade;
                          a periodic rebalance transfer pays the withdrawal fee)
  spot-spot, transfer     buy on A, withdraw, deposit, sell on B (needs the gap to last the transfer, and both
                          wallets open: closed deposits/withdrawals usually explain the big gaps)
  perp-perp               long the cheap perp, short the dear one, close when they converge (no transfer, margin
                          on both venues, funding difference while held)
Same-venue spot-vs-perp basis is another thread's study and is not logged here.

Every --every seconds every venue's bulk book ticker is fetched in parallel (one call per market, Coinbase per
product in its own slow loop). Quotes are put in USDT (USDC/FDUSD via Binance, USD via Kraken USDT/USD, KRW via
Upbit KRW-USDT), prices of 1000X-style perps divided back to one coin, and a quote more than --max-dev off the
coin's cross-venue median is dropped as a different coin / wrong scale (counted). For each coin on 2+ venues, every
ordered pair (A buy at ask, B sell at bid) of the same kind (spot-spot or perp-perp, different venues) is checked:
gross = bid_B / ask_A - 1. Only quotes fetched within --max-dt seconds of each other are compared.

Logged (gzip json lines, `--out`):
  {"k":"r", "t", "n": pairs checked, "nb": coins, "drop": mismatch drops, "lag": {market: fetch s}, "ok": [markets]}
  {"k":"x", "t", "x": [[base, A, B, ask_A, bid_B, askSz$_A, bidSz$_B, bid_A, ask_B, dt], ...]}
        crossed pairs (gross > 0) plus, once a minute, perp-perp pairs that crossed in the last --watch-h hours
        (their quotes give the convergence exit; for those gross can be < 0)
  {"k":"d", "t", base, A, B, "gross", "net", "usd": size where the marginal net reaches 0 (walk both books),
        "pnl": $ net at that size, "pnl_at": {size: $}, "dt": seconds between the two book reads}
        depth confirmation for crossed pairs with net >= --depth-min (books read a second or two after the ticker)
  {"k":"w", "t", "w": {venue: {coin: [dep_ok, wd_ok, min_wd_fee_coin]}}}  transfer status, every 30 min, from the
        venues with a public endpoint (gate, kucoin, bitget, htx, bithumb, coinbase); binance/bybit/okx/mexc/upbit
        need keys, so unknown there
  {"k":"f", "t", "f": {market: {base: [rate, interval_h]}}}  funding, every 10 min (perp-perp carry while held)
  {"k":"v", "t", "v": {market: {symbol: 24 h quote volume USD}}}  every 10 min
  {"k":"m", "t", "fee": {market: taker}, "fx": {...}}  once at start and hourly
  {"k":"s", "t", "s": {market: {symbol: [base, quote, price_mult]}}}  once at start (maps funding/volume symbols)

Fees are VIP-0 taker (tapes.py table). Not priced here: latency (the report treats a gap seen in two rounds as the
trustworthy count), withdrawal times, KRW account access (Upbit/Bithumb need Korean bank accounts).

    python capture.py --probe                                   # one round, counts per market, depth test
    python capture.py --hours 24 --out /tmp/ca/arb.jsonl.gz > /tmp/ca/arb.log 2>&1 &
Needs tapes.py next to it (or in ../cexwash). Bybit blocks US IPs: run from syd/sin.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import statistics
import sys
import threading
import time
from collections import defaultdict

_here = os.path.dirname(os.path.abspath(__file__))
for _p in (_here, os.path.join(_here, "..", "cexwash")):
    if os.path.exists(os.path.join(_p, "tapes.py")) and _p not in sys.path:
        sys.path.insert(0, _p)
import tapes as T  # noqa: E402

get, f = T.get, T.f
SPOT_Q = {"USDT", "USDC", "FDUSD", "USD", "KRW"}
MULT_RE = re.compile(r"^(1000000|100000|10000|1000|100)([A-Z].*)$")
BASE_ALIAS = {"XBT": "BTC", "XDG": "DOGE", "WBTC": None}
SIZES = (500, 1000, 2500, 5000, 10000, 25000, 50000, 100000)


def norm_base(base):
    """'1000PEPE' -> ('PEPE', 1000); 'XBT' -> ('BTC', 1). Returns (None, 1) for skipped bases."""
    b = (base or "").upper().replace("-", "")
    m = MULT_RE.match(b)
    k = 1.0
    if m:
        k, b = float(m.group(1)), m.group(2)
    if b in BASE_ALIAS:
        b = BASE_ALIAS[b]
    return b, k


def kind_of(name):
    return "perp" if name.endswith("_perp") else "spot"


def venue_of(name):
    return name.split("_")[0]


# ------------------------------------------------------------------ quotes: {symbol: (bid, ask, bidsz, asksz)} in quote ccy / base units
def q_binance(v):
    path = "/fapi/v1/ticker/bookTicker" if v.name == "binance_perp" else "/api/v3/ticker/bookTicker"
    d = get(v.host + path, tag=v.name) or []
    return {x["symbol"]: (f(x.get("bidPrice")), f(x.get("askPrice")), f(x.get("bidQty")), f(x.get("askQty")))
            for x in d if isinstance(x, dict)}


def q_bybit(v):
    d = get("https://api.bybit.com/v5/market/tickers", {"category": v.cat}, tag=v.name) or {}
    return {x["symbol"]: (f(x.get("bid1Price")), f(x.get("ask1Price")), f(x.get("bid1Size")), f(x.get("ask1Size")))
            for x in (d.get("result") or {}).get("list") or []}


def q_okx(v):
    d = get("https://www.okx.com/api/v5/market/tickers", {"instType": v.typ}, tag=v.name) or {}
    return {x["instId"]: (f(x.get("bidPx")), f(x.get("askPx")), f(x.get("bidSz")), f(x.get("askSz"))) for x in d.get("data") or []}


def q_gate_spot(v):
    d = get("https://api.gateio.ws/api/v4/spot/tickers", tag=v.name) or []
    return {x["currency_pair"]: (f(x.get("highest_bid")), f(x.get("lowest_ask")), f(x.get("highest_size")), f(x.get("lowest_size")))
            for x in d if isinstance(x, dict)}


def q_gate_perp(v):
    d = get("https://api.gateio.ws/api/v4/futures/usdt/tickers", tag=v.name) or []
    return {x["contract"]: (f(x.get("highest_bid")), f(x.get("lowest_ask")), f(x.get("highest_size")), f(x.get("lowest_size")))
            for x in d if isinstance(x, dict)}


def q_bitget(v):
    if v.name == "bitget_perp":
        d = get("https://api.bitget.com/api/v2/mix/market/tickers", {"productType": v.pt}, tag=v.name) or {}
    else:
        d = get("https://api.bitget.com/api/v2/spot/market/tickers", tag=v.name) or {}
    return {x["symbol"]: (f(x.get("bidPr")), f(x.get("askPr")), f(x.get("bidSz")), f(x.get("askSz"))) for x in d.get("data") or []}


def q_kucoin_spot(v):
    d = get("https://api.kucoin.com/api/v1/market/allTickers", tag=v.name) or {}
    return {x["symbol"]: (f(x.get("buy")), f(x.get("sell")), None, None) for x in (d.get("data") or {}).get("ticker") or []}


def q_kucoin_perp(v):
    d = get("https://api-futures.kucoin.com/api/v1/allTickers", tag=v.name) or {}
    rows = d.get("data") or []
    return {x["symbol"]: (f(x.get("bestBidPrice")), f(x.get("bestAskPrice")), f(x.get("bestBidSize")), f(x.get("bestAskSize")))
            for x in rows if isinstance(x, dict) and x.get("symbol")}


def q_mexc_perp(v):
    d = get("https://contract.mexc.com/api/v1/contract/ticker", tag=v.name) or {}
    return {x["symbol"]: (f(x.get("bid1")), f(x.get("ask1")), None, None) for x in d.get("data") or [] if isinstance(x, dict)}


def q_krw(v, syms):
    """Upbit / Bithumb: /v1/orderbook takes many markets per call; top level of each. A full sweep takes several
    seconds, so every chunk carries its own fetch time (5-tuples; the caller does not stamp these)."""
    out = {}
    for i in range(0, len(syms), 100):
        t0 = time.time()
        d = get(v.host + "/v1/orderbook", {"markets": ",".join(syms[i:i + 100])}, tag=v.name, tries=1) or []
        t = (t0 + time.time()) / 2
        for x in d if isinstance(d, list) else []:
            u = (x.get("orderbook_units") or [{}])[0]
            out[x.get("market")] = (f(u.get("bid_price")), f(u.get("ask_price")), f(u.get("bid_size")), f(u.get("ask_size")), t)
        time.sleep(0.11)
    return out


def q_kraken(v):
    d = get("https://api.kraken.com/0/public/Ticker", tag=v.name) or {}
    out = {}
    for k, x in (d.get("result") or {}).items():
        try:
            out[k] = (f(x["b"][0]), f(x["a"][0]), f(x["b"][2]), f(x["a"][2]))
        except Exception:  # noqa: BLE001
            pass
    return out


def q_htx(v):
    d = get("https://api.huobi.pro/market/tickers", tag=v.name) or {}
    return {x["symbol"]: (f(x.get("bid")), f(x.get("ask")), f(x.get("bidSize")), f(x.get("askSize"))) for x in d.get("data") or []}


QUOTERS = {"binance_spot": q_binance, "binance_perp": q_binance, "mexc_spot": q_binance, "bybit_spot": q_bybit,
           "bybit_perp": q_bybit, "okx_spot": q_okx, "okx_perp": q_okx, "gate_spot": q_gate_spot, "gate_perp": q_gate_perp,
           "bitget_spot": q_bitget, "bitget_perp": q_bitget, "kucoin_spot": q_kucoin_spot, "kucoin_perp": q_kucoin_perp,
           "mexc_perp": q_mexc_perp, "kraken_spot": q_kraken, "htx_spot": q_htx}
# upbit_spot / bithumb_spot: q_krw with the market list; coinbase_spot: per-product loop


# ------------------------------------------------------------------ depth: (bids, asks) as [(price, qty_base)] best first
def depth(name, sym, mult=1.0):
    v = T.REG[name]
    try:
        if name in ("binance_spot", "mexc_spot", "binance_perp"):
            p = "/fapi/v1/depth" if name == "binance_perp" else "/api/v3/depth"
            d = get(v.host + p, {"symbol": sym, "limit": 50}, tag=name) or {}
            b, a = d.get("bids"), d.get("asks")
        elif name.startswith("bybit"):
            d = (get("https://api.bybit.com/v5/market/orderbook", {"category": v.cat, "symbol": sym, "limit": 50}, tag=name) or {}).get("result") or {}
            b, a = d.get("b"), d.get("a")
        elif name.startswith("okx"):
            d = ((get("https://www.okx.com/api/v5/market/books", {"instId": sym, "sz": 50}, tag=name) or {}).get("data") or [{}])[0]
            b, a = d.get("bids"), d.get("asks")
        elif name == "gate_spot":
            d = get("https://api.gateio.ws/api/v4/spot/order_book", {"currency_pair": sym, "limit": 50}, tag=name) or {}
            b, a = d.get("bids"), d.get("asks")
        elif name == "gate_perp":
            d = get("https://api.gateio.ws/api/v4/futures/usdt/order_book", {"contract": sym, "limit": 50}, tag=name) or {}
            b = [(x["p"], x["s"]) for x in d.get("bids") or []]
            a = [(x["p"], x["s"]) for x in d.get("asks") or []]
        elif name == "bitget_spot":
            d = (get("https://api.bitget.com/api/v2/spot/market/orderbook", {"symbol": sym, "limit": 50}, tag=name) or {}).get("data") or {}
            b, a = d.get("bids"), d.get("asks")
        elif name == "bitget_perp":
            d = (get("https://api.bitget.com/api/v2/mix/market/merge-depth", {"symbol": sym, "productType": v.pt, "limit": 50}, tag=name) or {}).get("data") or {}
            b, a = d.get("bids"), d.get("asks")
        elif name == "kucoin_spot":
            d = (get("https://api.kucoin.com/api/v1/market/orderbook/level2_20", {"symbol": sym}, tag=name) or {}).get("data") or {}
            b, a = d.get("bids"), d.get("asks")
        elif name == "kucoin_perp":
            d = (get("https://api-futures.kucoin.com/api/v1/level2/depth20", {"symbol": sym}, tag=name) or {}).get("data") or {}
            b, a = d.get("bids"), d.get("asks")
        elif name == "mexc_perp":
            d = (get(f"https://contract.mexc.com/api/v1/contract/depth/{sym}", {"limit": 50}, tag=name) or {}).get("data") or {}
            b, a = d.get("bids"), d.get("asks")
        elif name in ("upbit_spot", "bithumb_spot"):
            d = (get(v.host + "/v1/orderbook", {"markets": sym}, tag=name) or [{}])[0]
            us = d.get("orderbook_units") or []
            b = [(u["bid_price"], u["bid_size"]) for u in us]
            a = [(u["ask_price"], u["ask_size"]) for u in us]
        elif name == "coinbase_spot":
            d = get(f"https://api.exchange.coinbase.com/products/{sym}/book", {"level": 2}, tag=name) or {}
            b, a = (d.get("bids") or [])[:50], (d.get("asks") or [])[:50]
        elif name == "kraken_spot":
            d = (get("https://api.kraken.com/0/public/Depth", {"pair": sym, "count": 50}, tag=name) or {}).get("result") or {}
            d = next(iter(d.values()), {})
            b, a = d.get("bids"), d.get("asks")
        elif name == "htx_spot":
            d = (get("https://api.huobi.pro/market/depth", {"symbol": sym, "type": "step0", "depth": 20}, tag=name) or {}).get("tick") or {}
            b, a = d.get("bids"), d.get("asks")
        else:
            return None
        cv = lambda rows: [(float(r[0]), float(r[1]) * mult) for r in rows or [] if float(r[1]) > 0]  # noqa: E731
        bids = sorted(cv(b), key=lambda x: -x[0])
        asks = sorted(cv(a), key=lambda x: x[0])
        return (bids, asks) if bids and asks else None
    except Exception as e:  # noqa: BLE001
        T.LAST_ERR[name] = f"depth {type(e).__name__}: {e}"
        return None


def walk(asks_usd, bids_usd, fee_a, fee_b, sizes=SIZES):
    """asks_usd / bids_usd: [(price_usdt, qty)] best first. Buy on A's asks, sell the same qty on B's bids, while the
    marginal unit still nets > 0 after both taker fees. Returns (usd_spent, pnl_usd, {size: pnl at <= size})."""
    i = j = 0
    qa = asks_usd[0][1] if asks_usd else 0
    qb = bids_usd[0][1] if bids_usd else 0
    spent = pnl = 0.0
    at = {}
    pend = list(sizes)
    while i < len(asks_usd) and j < len(bids_usd):
        pa, pb = asks_usd[i][0], bids_usd[j][0]
        m = pb * (1 - fee_b) - pa * (1 + fee_a)
        if m <= 0:
            break
        q = min(qa, qb)
        # record pnl at each size threshold crossed inside this chunk
        while pend and spent + q * pa >= pend[0]:
            dq = (pend[0] - spent) / pa
            at[pend[0]] = round(pnl + dq * m, 2)
            pend.pop(0)
        spent += q * pa
        pnl += q * m
        qa -= q; qb -= q
        if qa <= 1e-15:
            i += 1; qa = asks_usd[i][1] if i < len(asks_usd) else 0
        if qb <= 1e-15:
            j += 1; qb = bids_usd[j][1] if j < len(bids_usd) else 0
    for s in pend:
        at[s] = round(pnl, 2)   # capped by available crossed depth
    return round(spent, 2), round(pnl, 2), at


# ------------------------------------------------------------------ transfer status / funding / volume
def transfer_status():
    out = {}

    def put(v, coin, dep, wd, fee, contracts=()):
        if not coin: return
        b, _ = norm_base(coin)
        if not b: return
        cs = sorted({str(c).strip().lower() for c in contracts if c and len(str(c).strip()) >= 20})
        out.setdefault(v, {})[b] = [bool(dep), bool(wd), fee, cs]

    def addrs(ch, *keys):
        return [c.get(k) for c in ch for k in keys if isinstance(c, dict) and c.get(k)]

    d = get("https://api.gateio.ws/api/v4/spot/currencies", tag="w_gate") or []
    for x in d if isinstance(d, list) else []:
        ch = x.get("chains") or []
        dep = any(not c.get("deposit_disabled") for c in ch) if ch else not x.get("deposit_disabled")
        wd = any(not c.get("withdraw_disabled") for c in ch) if ch else not x.get("withdraw_disabled")
        if x.get("delisted"): dep = wd = False
        put("gate", x.get("currency"), dep, wd, None, addrs(ch, "addr", "contract_address"))
    d = (get("https://api.kucoin.com/api/v3/currencies", tag="w_kucoin") or {}).get("data") or []
    for x in d:
        ch = x.get("chains") or []
        fees = [f(c.get("withdrawalMinFee")) for c in ch if c.get("isWithdrawEnabled") and f(c.get("withdrawalMinFee")) is not None]
        put("kucoin", x.get("currency"), any(c.get("isDepositEnabled") for c in ch), any(c.get("isWithdrawEnabled") for c in ch), min(fees) if fees else None,
            addrs(ch, "contractAddress"))
    d = (get("https://api.bitget.com/api/v2/spot/public/coins", tag="w_bitget") or {}).get("data") or []
    for x in d:
        ch = x.get("chains") or []
        ok = lambda c, k: str(c.get(k)).lower() == "true"  # noqa: E731
        fees = [f(c.get("withdrawFee")) for c in ch if ok(c, "withdrawable") and f(c.get("withdrawFee")) is not None]
        put("bitget", x.get("coin"), any(ok(c, "rechargeable") for c in ch), any(ok(c, "withdrawable") for c in ch), min(fees) if fees else None,
            addrs(ch, "contractAddress"))
    d = (get("https://api.huobi.pro/v2/reference/currencies", tag="w_htx") or {}).get("data") or []
    for x in d:
        ch = x.get("chains") or []
        fees = [f(c.get("transactFeeWithdraw")) for c in ch if c.get("withdrawStatus") == "allowed" and f(c.get("transactFeeWithdraw")) is not None]
        put("htx", str(x.get("currency", "")).upper(), any(c.get("depositStatus") == "allowed" for c in ch),
            any(c.get("withdrawStatus") == "allowed" for c in ch), min(fees) if fees else None, addrs(ch, "contractAddress", "addr"))
    d = (get("https://api.bithumb.com/public/assetsstatus/ALL", tag="w_bithumb") or {}).get("data") or {}
    for k, x in d.items() if isinstance(d, dict) else []:
        if isinstance(x, dict):
            put("bithumb", k, x.get("deposit_status") == 1, x.get("withdrawal_status") == 1, None)
    d = get("https://api.exchange.coinbase.com/currencies", tag="w_coinbase") or []
    for x in d if isinstance(d, list) else []:
        on = x.get("status") == "online"
        nets = x.get("supported_networks") or []
        put("coinbase", x.get("id"), on, on, None, addrs(nets, "contract_address") + [((x.get("details") or {}).get("network_contract_address"))])
    return out


def funding():
    out = defaultdict(dict)
    iv = {}
    for x in get("https://fapi.binance.com/fapi/v1/fundingInfo", tag="f_binance") or []:
        if isinstance(x, dict): iv[x.get("symbol")] = f(x.get("fundingIntervalHours"))
    for x in get("https://fapi.binance.com/fapi/v1/premiumIndex", tag="f_binance") or []:
        if isinstance(x, dict) and str(x.get("symbol", "")).endswith("USDT"):
            out["binance_perp"][x["symbol"]] = [f(x.get("lastFundingRate")), iv.get(x["symbol"]) or 8.0]
    biv = {}
    cur = ""
    for _ in range(5):
        d = (get("https://api.bybit.com/v5/market/instruments-info", {"category": "linear", "limit": 1000, **({"cursor": cur} if cur else {})}, tag="f_bybit") or {}).get("result") or {}
        for it in d.get("list") or []:
            biv[it["symbol"]] = (f(it.get("fundingInterval")) or 480) / 60
        cur = d.get("nextPageCursor") or ""
        if not cur: break
    for x in ((get("https://api.bybit.com/v5/market/tickers", {"category": "linear"}, tag="f_bybit") or {}).get("result") or {}).get("list") or []:
        if x.get("fundingRate") not in (None, ""):
            out["bybit_perp"][x["symbol"]] = [f(x.get("fundingRate")), biv.get(x["symbol"], 8.0)]
    giv = {x["name"]: (f(x.get("funding_interval")) or 28800) / 3600 for x in get("https://api.gateio.ws/api/v4/futures/usdt/contracts", tag="f_gate") or [] if isinstance(x, dict)}
    for x in get("https://api.gateio.ws/api/v4/futures/usdt/tickers", tag="f_gate") or []:
        if isinstance(x, dict):
            out["gate_perp"][x["contract"]] = [f(x.get("funding_rate")), giv.get(x["contract"], 8.0)]
    for x in (get("https://api.bitget.com/api/v2/mix/market/current-fund-rate", {"productType": "USDT-FUTURES"}, tag="f_bitget") or {}).get("data") or []:
        out["bitget_perp"][x["symbol"]] = [f(x.get("fundingRate")), f(x.get("fundingRateInterval")) or 8.0]
    for x in (get("https://contract.mexc.com/api/v1/contract/funding_rate", tag="f_mexc") or {}).get("data") or []:
        if isinstance(x, dict):
            out["mexc_perp"][x["symbol"]] = [f(x.get("fundingRate")), f(x.get("collectCycle")) or 8.0]
    for x in (get("https://api-futures.kucoin.com/api/v1/contracts/active", tag="f_kucoin") or {}).get("data") or []:
        g = f(x.get("fundingRateGranularity"))
        out["kucoin_perp"][x["symbol"]] = [f(x.get("fundingFeeRate")), g / 3.6e6 if g else 8.0]
    # OKX needs one call per instrument: sampled from the most liquid 150 in the main loop's market list
    return out


def okx_funding(insts):
    out = {}
    for s in insts:
        d = ((get("https://www.okx.com/api/v5/public/funding-rate", {"instId": s}, tag="f_okx") or {}).get("data") or [{}])[0]
        r = f(d.get("fundingRate"))
        if r is not None:
            ft, nt = f(d.get("fundingTime")), f(d.get("nextFundingTime"))
            out[s] = [r, round((nt - ft) / 3.6e6, 2) if ft and nt and nt > ft else 8.0]
        time.sleep(0.12)
    return out


def contract_mismatch(w, b, A, B):
    """True when both venues publish contract addresses for coin b and none is shared (same ticker, different
    token). None when either side is unknown (binance/bybit/okx/mexc/upbit/kraken publish none without keys)."""
    ca = ((w or {}).get(venue_of(A)) or {}).get(b)
    cb = ((w or {}).get(venue_of(B)) or {}).get(b)
    if not ca or not cb or len(ca) < 4 or not ca[3] or not cb[3]:
        return None
    return not (set(ca[3]) & set(cb[3]))


# ------------------------------------------------------------------ capture
class Capture:
    def __init__(self, a):
        self.a = a
        self.names = [x for x in (a.only.split(",") if a.only else T.REG) if x]
        self.mk = {}       # market -> {symbol: (base, quote, mult_contract, k_price)}
        self.q = {}        # market -> {symbol: (bid, ask, bidsz, asksz, t)}
        self.lag = {}
        self.fx = {}
        self.cb_quotes = {}
        self.lock = threading.Lock()
        self.watch = {}    # (base, A, B) -> last cross time (perp-perp)
        self.depth_last = {}
        self.vol = {}
        self.out = None
        self.logged = {}     # (base, A, B) -> (askA, bidB, t) last row written (rows repeat only on change or each 60 s)
        self.prev_keys = set()
        self.w = {}
        self.fxv = {}         # KRW venue -> its own KRW->USDT rate
        self.krw_quotes = {}
        self.depth_busy = False

    def write(self, rec):
        if self.out is None: return
        with self.lock:
            self.out.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def load_markets(self):
        for n in self.names:
            v = T.REG[n]
            ms = v.markets() or []
            keep = {}
            for m in ms:
                q = (m.get("quote") or "").upper()
                if kind_of(n) == "spot" and q not in SPOT_Q: continue
                if kind_of(n) == "perp" and q not in ("USDT",): continue
                b, k = norm_base(m.get("base"))
                if not b or b in T.STABLE or b in ("USDE", "DAI", "TUSD", "PYUSD", "USD1", "EUR", "KRW"): continue
                keep[m["s"]] = (b, q, m.get("mult") or 1.0, k)
            self.mk[n] = keep
            print(f"markets {n:14s} {len(ms):5d} -> {len(keep):5d} kept ({T.LAST_ERR.get(n) if not keep else 'ok'})", flush=True)

    def refresh_fx(self):
        fx = {"USDT": 1.0}
        d = get("https://api.binance.com/api/v3/ticker/bookTicker", {"symbols": '["USDCUSDT","FDUSDUSDT"]'}, tag="fx") or []
        for x in d if isinstance(d, list) else []:
            mid = (f(x["bidPrice"]) + f(x["askPrice"])) / 2
            fx[x["symbol"][:-4]] = mid
        k = (get("https://api.kraken.com/0/public/Ticker", {"pair": "USDTZUSD"}, tag="fx") or {}).get("result") or {}
        x = next(iter(k.values()), None)
        if x:
            fx["USD"] = 1.0 / ((f(x["b"][0]) + f(x["a"][0])) / 2)      # USD -> USDT
        u = get("https://api.upbit.com/v1/ticker", {"markets": "KRW-USDT"}, tag="fx") or []
        if u:
            fx["KRW"] = 1.0 / float(u[0]["trade_price"])
        fx.setdefault("USDC", 1.0); fx.setdefault("FDUSD", 1.0); fx.setdefault("USD", 1.0); fx.setdefault("KRW", 1 / 1400)
        self.fx = fx

    def fetch_one(self, n, res):
        t0 = time.time()
        v = T.REG[n]
        try:
            if n in ("upbit_spot", "bithumb_spot"):
                with self.lock:
                    qs = dict(self.krw_quotes.get(n) or {})
            elif n == "coinbase_spot":
                with self.lock:
                    qs = dict(self.cb_quotes)
            else:
                qs = QUOTERS[n](v)
        except Exception as e:  # noqa: BLE001
            T.LAST_ERR[n] = f"quote {type(e).__name__}: {e}"; qs = {}
        t1 = time.time()
        if n not in ("coinbase_spot", "upbit_spot", "bithumb_spot"):    # those carry their own times
            qs = {s: (*x, (t0 + t1) / 2) for s, x in qs.items()}
            self.lag[n] = round(t1 - t0, 2)
        res[n] = qs

    def krw_loop(self, n, stop):
        """Upbit / Bithumb sweeps take 4-10 s, so they run in their own loop (chunk-stamped quotes) instead of holding
        up every round. Each sweep also reads the venue's own KRW-USDT book: KRW prices are put in USDT at that
        venue's rate (Bithumb's USDT trades ~0.5% off Upbit's, which made fake Bithumb gaps on 12-08)."""
        v = T.REG[n]
        while not stop.is_set():
            t0 = time.time()
            try:
                qs = q_krw(v, self.krw_syms(n) + ["KRW-USDT"])
            except Exception as e:  # noqa: BLE001
                T.LAST_ERR[n] = f"quote {type(e).__name__}: {e}"; qs = {}
            u = qs.pop("KRW-USDT", None)
            if u and u[0] and u[1]:
                with self.lock:
                    self.fxv[n] = 2.0 / (u[0] + u[1])
            if qs:
                with self.lock:
                    self.krw_quotes[n] = qs
            self.lag[n] = round(time.time() - t0, 2)
            stop.wait(max(0.5, self.a.every - (time.time() - t0)))

    def fxq(self, n, quote):
        if quote == "KRW" and n in self.fxv:
            return self.fxv[n]
        return self.fx.get(quote, 1.0)

    def krw_syms(self, n):
        """KRW-venue markets whose coin trades on another venue (the rest can't make a pair)."""
        others = {b for m, mk in self.mk.items() if venue_of(m) != venue_of(n) for (b, *_r) in mk.values()}
        return [s for s, x in self.mk.get(n, {}).items() if x[0] in others]

    def coinbase_loop(self, stop):
        """Coinbase has no bulk book ticker: poll /ticker per product (~4/s) for coins on another venue."""
        v = "coinbase_spot"
        while not stop.is_set():
            others = {b for n, m in self.mk.items() if n != v for (b, *_r) in m.values()}
            syms = [s for s, x in self.mk.get(v, {}).items() if x[0] in others]
            for s in syms:
                if stop.is_set(): break
                t0 = time.time()
                d = get(f"https://api.exchange.coinbase.com/products/{s}/ticker", tag=v, tries=1) or {}
                t1 = time.time()
                if d.get("bid"):
                    with self.lock:
                        self.cb_quotes[s] = (f(d["bid"]), f(d["ask"]), f(d.get("bid_size")), f(d.get("ask_size")), (t0 + t1) / 2)
                time.sleep(max(0.0, 0.26 - (t1 - t0)))

    def round(self):
        res = {}
        th = [threading.Thread(target=self.fetch_one, args=(n, res), daemon=True) for n in self.names]
        for t in th: t.start()
        for t in th: t.join(timeout=self.a.every * 0.9)
        for n, qs in res.items():
            if qs: self.q[n] = qs
        return res

    def pairs(self, now):
        """Build {base: [(market, kind, bid, ask, bid$, ask$, t, fee, sym)]} in USDT and compare."""
        by = defaultdict(list)
        for n, qs in self.q.items():
            mk = self.mk.get(n, {})
            fee = T.REG[n].fee
            for s, (bid, ask, bsz, asz, t) in qs.items():
                if s not in mk or not bid or not ask or bid <= 0 or ask <= 0 or ask < bid * 0.5: continue
                if now - t > self.a.stale: continue
                b, quote, cm, k = mk[s]
                fxq = self.fxq(n, quote)
                u = fxq / k
                cmult = cm if n in ("okx_perp", "gate_perp", "kucoin_perp", "mexc_perp") else 1.0
                bu, au = bid * u, ask * u
                bd = bsz * cmult * bid * fxq if bsz else None     # $ at the top level (size in contract units x price per unit)
                ad = asz * cmult * ask * fxq if asz else None
                by[b].append((n, kind_of(n), bu, au, bd, ad, t, fee, s))
        crossed, nchk, drop = [], 0, 0
        watch_rows = []
        for b, rows in by.items():
            if len({r[0] for r in rows}) < 2: continue
            med = statistics.median((r[2] + r[3]) / 2 for r in rows)
            ok = []
            for r in rows:
                if abs((r[2] + r[3]) / 2 / med - 1) > self.a.max_dev: drop += 1
                else: ok.append(r)
            for A in ok:
                for B in ok:
                    if A is B or A[1] != B[1] or venue_of(A[0]) == venue_of(B[0]): continue
                    if abs(A[6] - B[6]) > self.a.max_dt: continue
                    nchk += 1
                    gross = B[2] / A[3] - 1
                    key = (b, A[0], B[0])
                    row = [b, A[0], B[0], round(A[3], 10), round(B[2], 10), r0(A[5]), r0(B[4]), round(A[2], 10), round(B[3], 10),
                           round(abs(A[6] - B[6]), 2)]
                    if gross > 0:
                        crossed.append((gross, gross - A[7] - B[7], row, A, B))
                        if A[1] == "perp" and gross - A[7] - B[7] > 0 and gross < self.a.max_gross: self.watch[key] = now
                    elif A[1] == "perp" and key in self.watch:
                        if now - self.watch[key] > self.a.watch_h * 3600: del self.watch[key]
                        else: watch_rows.append(row)
        return by, crossed, watch_rows, nchk, drop

    def confirm(self, cands):
        """Depth walk for the best crossed pairs (net >= depth_min), at most --depth-max per round."""
        cands = [c for c in cands if not contract_mismatch(self.w, c[2][0], c[3][0], c[4][0])]
        cands = sorted(cands, key=lambda c: -c[1] * min(c[2][5] or 1e3, c[2][6] or 1e3))[: self.a.depth_max]
        for gross, net, row, A, B in cands:
            res = {}

            def rd(side, r):
                mk = self.mk[r[0]][r[8]]
                cm = mk[2] if r[0] in ("okx_perp", "gate_perp", "kucoin_perp", "mexc_perp") else 1.0
                res[side] = (depth(r[0], r[8], cm), time.time(), self.fxq(r[0], mk[1]) / mk[3])
            ta = threading.Thread(target=rd, args=("a", A)); tb = threading.Thread(target=rd, args=("b", B))
            ta.start(); tb.start(); ta.join(15); tb.join(15)
            if not (res.get("a") and res.get("b") and res["a"][0] and res["b"][0]):
                continue
            (da, tA, ua), (db, tB, ub) = res["a"], res["b"]
            mka, mkb = self.mk[A[0]][A[8]][3], self.mk[B[0]][B[8]][3]
            asks = [(p * ua, q * mka) for p, q in da[1]]      # qty back to one coin units for 1000X contracts
            bids = [(p * ub, q * mkb) for p, q in db[0]]
            spent, pnl, at = walk(asks, bids, A[7], B[7])
            g2 = bids[0][0] / asks[0][0] - 1
            self.write({"k": "d", "t": round(time.time(), 1), "b": row[0], "A": A[0], "B": B[0], "gross_tk": round(gross, 6),
                        "gross": round(g2, 6), "net": round(g2 - A[7] - B[7], 6), "usd": spent, "pnl": pnl, "pnl_at": at,
                        "dt": round(abs(tA - tB), 2)})

    def side_loop(self, stop):
        """Every 10 min volume + funding, every 30 min transfer status, hourly fx/fees."""
        last_v = last_w = last_m = 0.0
        while not stop.is_set():
            now = time.time()
            try:
                if now - last_m > 3600:
                    self.refresh_fx()
                    self.write({"k": "m", "t": round(now, 1), "fee": {n: T.REG[n].fee for n in self.names}, "fx": self.fx})
                    last_m = now
                if now - last_v > 600:
                    vv = {}
                    for n in self.names:
                        if n == "coinbase_spot": continue
                        tk = T.REG[n].tickers() or {}
                        mk = self.mk.get(n, {})
                        vv[n] = {s: round(x[2] * self.fx.get(mk[s][1], 1.0)) for s, x in tk.items() if s in mk and x and x[2]}
                    self.vol = vv
                    self.write({"k": "v", "t": round(time.time(), 1), "v": vv})
                    fu = funding()
                    okx = sorted(self.mk.get("okx_perp", {}), key=lambda s: -vv.get("okx_perp", {}).get(s, 0))[:150]
                    if "okx_perp" in self.names: fu["okx_perp"] = okx_funding(okx)
                    self.write({"k": "f", "t": round(time.time(), 1), "f": fu})
                    last_v = now
                if now - last_w > 1800:
                    w = transfer_status()
                    if w: self.w = w
                    self.write({"k": "w", "t": round(time.time(), 1), "w": w})
                    last_w = now
            except Exception as e:  # noqa: BLE001
                print(f"side loop error {type(e).__name__}: {e}", flush=True)
            stop.wait(20)

    def run(self):
        a = self.a
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        self.out = gzip.open(a.out, "at")
        self.refresh_fx()
        self.load_markets()
        self.write({"k": "s", "t": round(time.time(), 1), "s": {n: {s: [x[0], x[1], x[3]] for s, x in m.items()} for n, m in self.mk.items()}})
        stop = threading.Event()
        threading.Thread(target=self.side_loop, args=(stop,), daemon=True).start()
        if "coinbase_spot" in self.names:
            threading.Thread(target=self.coinbase_loop, args=(stop,), daemon=True).start()
        for n in ("upbit_spot", "bithumb_spot"):
            if n in self.names:
                threading.Thread(target=self.krw_loop, args=(n, stop), daemon=True).start()
        t_end = time.time() + a.hours * 3600
        i = 0
        last_flush = time.time()
        stats = defaultdict(int)
        while time.time() < t_end:
            t0 = time.time()
            res = self.round()
            now = time.time()
            by, crossed, watch_rows, nchk, drop = self.pairs(now)
            rows, cur = [], set()
            for g, net, row, A, B in crossed:
                if net <= 0: continue           # crossed by less than the two taker fees: never tradable, not logged
                key = (row[0], row[1], row[2])
                cur.add(key)
                last = self.logged.get(key)
                if last is None or last[0] != row[3] or last[1] != row[4] or now - last[2] >= 60:
                    rows.append(row); self.logged[key] = (row[3], row[4], now)
            ended = [list(k) for k in self.prev_keys - cur]
            for k in ended: self.logged.pop(tuple(k), None)
            self.prev_keys = cur
            if i % max(1, int(60 / a.every)) == 0:
                rows += [r for r in watch_rows if (r[0], r[1], r[2]) not in cur]
            if ended:
                self.write({"k": "e", "t": round(now, 1), "e": ended})
            self.write({"k": "r", "t": round(now, 1), "n": nchk, "nb": len(by), "drop": drop, "nx": len(crossed),
                        "nnet": sum(1 for c in crossed if c[1] > 0), "lag": self.lag, "ok": sorted(n for n, q in res.items() if q),
                        "fxk": {n: round(1 / x, 2) for n, x in self.fxv.items()}})
            if rows:
                self.write({"k": "x", "t": round(now, 1), "x": rows})
            cands = [c for c in crossed if a.depth_min <= c[1] and c[0] < a.max_gross]
            if cands and not self.depth_busy:      # depth reads run beside the rounds, one batch at a time
                self.depth_busy = True

                def _bg(c=cands):
                    try:
                        self.confirm(c)
                    finally:
                        self.depth_busy = False
                threading.Thread(target=_bg, daemon=True).start()
            stats["x"] += len(crossed); stats["net"] += sum(1 for c in crossed if c[1] > 0)
            i += 1
            if time.time() - last_flush > 60:
                self.out.flush(); last_flush = time.time()
            if i % max(1, int(600 / a.every)) == 1:
                miss = [n for n in self.names if not res.get(n)]
                print(f"{time.strftime('%H:%M:%S', time.gmtime())} round {i}: coins {len(by)} pairs {nchk} crossed {len(crossed)} "
                      f"net>0 {stats['net']} (total) watch {len(self.watch)} drop {drop} missing {miss} "
                      + " ".join(f"{m}:{T.LAST_ERR.get(m, '')[:60]}" for m in miss), flush=True)
            time.sleep(max(0.0, a.every - (time.time() - t0)))
        stop.set()
        self.out.close()
        print("DONE", flush=True)


def r0(x):
    return None if x is None else round(x)


def probe(a):
    c = Capture(a)
    c.refresh_fx()
    print("fx", {k: round(v, 6) for k, v in c.fx.items()})
    c.load_markets()
    if "coinbase_spot" in c.names:   # a few products so the probe has Coinbase quotes
        for s in [s for s, x in c.mk.get("coinbase_spot", {}).items() if x[0] in ("BTC", "ETH", "SOL")][:6]:
            d = get(f"https://api.exchange.coinbase.com/products/{s}/ticker", tag="coinbase_spot") or {}
            if d.get("bid"): c.cb_quotes[s] = (f(d["bid"]), f(d["ask"]), f(d.get("bid_size")), f(d.get("ask_size")), time.time())
    for n in ("upbit_spot", "bithumb_spot"):
        if n in c.names:
            qs = q_krw(T.REG[n], c.krw_syms(n) + ["KRW-USDT"])
            u = qs.pop("KRW-USDT", None)
            if u and u[0]: c.fxv[n] = 2.0 / (u[0] + u[1])
            c.krw_quotes[n] = qs
    print("KRW per venue (KRW per USDT): " + " ".join(f"{n}={1 / x:.2f}" for n, x in c.fxv.items()) + f"  (global {1 / c.fx['KRW']:.2f})")
    res = c.round()
    for n in c.names:
        qs = res.get(n) or {}
        mk = c.mk.get(n, {})
        hit = [s for s in qs if s in mk]
        btc = next((s for s in hit if mk[s][0] == "BTC" and mk[s][1] == "USDT"), None) or next((s for s in hit if mk[s][0] == "BTC" and mk[s][1] in ("KRW", "USD")), None)
        print(f"quotes {n:14s} {len(qs):5d} matched {len(hit):5d} lag {c.lag.get(n)}s BTC {btc} {qs.get(btc)}"
              + ("" if qs else f"  !! {T.LAST_ERR.get(n)}"), flush=True)
    for n in ("upbit_spot", "bithumb_spot"):
        ts = [x[4] for x in (res.get(n) or {}).values()]
        if ts: print(f"   {n} chunk times span {max(ts) - min(ts):.1f}s over {len(ts)} quotes ({len(c.krw_syms(n))} pairable)")
    c.w = transfer_status()
    by, crossed, _w, nchk, drop = c.pairs(time.time())
    pos = [x for x in crossed if x[1] > 0]
    mm = [x for x in pos if contract_mismatch(c.w, x[2][0], x[2][1], x[2][2])]
    print(f"coins {len(by)} pairs {nchk} crossed {len(crossed)} net>0 {len(pos)} (gross < 1% {sum(1 for x in pos if x[0] < 0.01)}, "
          f"1-10% {sum(1 for x in pos if 0.01 <= x[0] < 0.1)}, >= 10% {sum(1 for x in pos if x[0] >= 0.1)}; contract mismatch {len(mm)}) drop {drop}")
    for g, n, row, A, B in sorted(pos, key=lambda x: -x[1])[:10] + sorted([x for x in pos if x[0] < 0.1], key=lambda x: -x[1])[:15]:
        cm = contract_mismatch(c.w, row[0], row[1], row[2])
        print(f"   {row[0]:10s} buy {row[1]:13s} {row[3]:.6g} sell {row[2]:13s} {row[4]:.6g} gross {g:+.3%} net {n:+.3%} top$ {row[5]}/{row[6]} "
              f"contracts {'DIFFERENT' if cm else ('same' if cm is False else 'unknown')}")
    print("depth test (BTC):")
    for n in c.names:
        s = next((s for s, x in c.mk.get(n, {}).items() if x[0] == "BTC" and x[1] in ("USDT", "KRW", "USD")), None)
        if not s:
            print(f"   {n:14s} no BTC market"); continue
        cm = c.mk[n][s][2] if n in ("okx_perp", "gate_perp", "kucoin_perp", "mexc_perp") else 1.0
        d = depth(n, s, cm)
        print(f"   {n:14s} {s:12s} " + (f"bids {len(d[0])} asks {len(d[1])} best {d[0][0]} / {d[1][0]}" if d else f"!! {T.LAST_ERR.get(n)}"), flush=True)
    w = c.w
    print(f"transfer status: " + " ".join(f"{k}={len(v)}" for k, v in w.items()))
    for k, v in w.items():
        print(f"   {k:9s} coins with contracts {sum(1 for x in v.values() if x[3]):5d}  BTC {v.get('BTC')[:3] if v.get('BTC') else None} USDC {v.get('USDC', [0, 0, 0, []])[3][:2]}")
    t0 = time.time(); fu = funding()
    fu["okx_perp"] = okx_funding(["BTC-USDT-SWAP", "ETH-USDT-SWAP"])
    print(f"funding ({time.time() - t0:.1f}s): " + " ".join(f"{k}={len(v)}" for k, v in fu.items()))
    for k, v in fu.items():
        s = next((s for s in v if s in ("BTCUSDT", "BTC_USDT", "XBTUSDTM", "BTC-USDT-SWAP")), None)
        ivs = defaultdict(int)
        for x in v.values():
            ivs[x[1]] += 1
        print(f"   {k:13s} {s} {v.get(s)}  intervals h: " + " ".join(f"{h:g}={n}" for h, n in sorted(ivs.items(), key=lambda kv: -kv[1])[:5]))
    print("PROBE DONE")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--only", default="", help="comma list of markets (default all 19)")
    ap.add_argument("--hours", type=float, default=24.0)
    ap.add_argument("--every", type=float, default=10.0, help="seconds between rounds")
    ap.add_argument("--out", default="/tmp/ca/arb.jsonl.gz")
    ap.add_argument("--max-dt", type=float, default=3.0, help="compare quotes fetched within this many seconds")
    ap.add_argument("--stale", type=float, default=30.0, help="drop quotes older than this (Coinbase loop)")
    ap.add_argument("--max-dev", type=float, default=0.3, help="drop a quote this far from the coin's cross-venue median")
    ap.add_argument("--max-gross", type=float, default=0.1, help="no depth read / perp watch above this gross gap (mostly different coins)")
    ap.add_argument("--depth-min", type=float, default=0.001, help="depth read for crossed pairs netting at least this")
    ap.add_argument("--depth-max", type=int, default=12, help="depth reads per round")
    ap.add_argument("--watch-h", type=float, default=24.0, help="keep logging a perp-perp pair this long after its last cross")
    ap.add_argument("--stop", action="store_true", help="stop every other running capture.py (helper has no pkill) and exit")
    a = ap.parse_args()
    if a.stop:
        import signal
        me, n = os.getpid(), 0
        for pid in os.listdir("/proc"):
            if not pid.isdigit() or int(pid) == me: continue
            try:
                cmd = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
            except OSError:
                continue
            if any(c.endswith(b"capture.py") for c in cmd) and b"--stop" not in cmd:
                os.kill(int(pid), signal.SIGTERM); n += 1
                print("stopped", pid, b" ".join(cmd).decode(errors="replace")[:120])
        print(f"stopped {n} capture process(es)"); return
    bad = [x for x in a.only.split(",") if x and x not in T.REG]
    if bad:
        sys.exit(f"unknown market(s) {bad}; known: {','.join(T.REG)}")
    if a.probe:
        probe(a); return
    print(f"start {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC, every {a.every}s for {a.hours}h -> {a.out}", flush=True)
    Capture(a).run()


if __name__ == "__main__":
    main()
