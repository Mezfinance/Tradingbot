"""CEX wash-bot study, step 1: public trade tapes for every listed market on the shortbook's venues (read only).

Question (Jerome, 12-07): CEX tapes carry no wallet ids, but wash/volume bots still print on a rhythm (evenly
spaced prints, repeated sizes, alternating or same-side bursts). Are any of them predictable enough to trade ahead
of? This script only collects: for every market it pulls the venue's most recent public trades (one REST call,
the deepest the venue allows) plus a bulk ticker (bid/ask/24 h quote volume). rhythm.py does the detection.

Stdlib only, no keys, places no orders. Bybit blocks US IPs: run from syd/sin.

    python tapes.py --probe                                  # one symbol per market, parsed rows (check first)
    python tapes.py --out /tmp/cw/tapes.jsonl.gz [--only bybit_spot,gate_perp] [--min-qvol 0] [--max-per 0]

Output: one gzip json line per market symbol:
  {"v": market, "s": symbol, "base", "quote", "usd": quote->USD factor, "bid", "ask", "qv_usd": 24 h quote volume
   in USD (None when the venue has no bulk ticker), "at": fetch time s, "fee": taker fee fraction (VIP 0, approx),
   "t": [ms], "side": [+1 taker buy / -1 taker sell], "p": [price], "q": [base qty]}   (sorted by time)
Resumable: symbols already in --out are skipped. Every venue runs in its own thread at its own pace; a broken
adapter costs that market only (errors printed with the venue's reply).

Tape depth per call (venue maximum): binance/mexc/gate/coinbase/kraken 1000, htx 2000, okx/upbit/bithumb 500,
bitget spot 500 / perp 100, kucoin 100, mexc perp 100, bybit spot 60 / perp 1000. A 60-100 trade tape is thin
for rhythm stats; the websocket capture (step 3) fills those in for flagged symbols.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

UA = {"User-Agent": "Mozilla/5.0 (research)", "Accept": "application/json"}
STABLE = {"USDT", "USDC", "USD", "FDUSD"}
_CA = os.environ.get("CW_CA") or ("/root/.ccr/ca-bundle.crt" if os.path.exists("/root/.ccr/ca-bundle.crt") else None)
_CTX = ssl.create_default_context(cafile=_CA) if _CA else ssl.create_default_context()
LAST_ERR: dict[str, str] = {}


def get(url, params=None, post=None, tag="?", tries=3):
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    for a in range(tries):
        try:
            data = json.dumps(post).encode() if post is not None else None
            hdr = dict(UA, **({"Content-Type": "application/json"} if post is not None else {}))
            req = urllib.request.Request(url, data=data, headers=hdr)
            with urllib.request.urlopen(req, timeout=20, context=_CTX) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode()[:200]
            except Exception:  # noqa: BLE001
                pass
            LAST_ERR[tag] = f"HTTP {e.code} {url[:110]} {body!r}"
            if e.code in (418, 429, 503):
                time.sleep(3 * (a + 1)); continue
            return None
        except Exception as e:  # noqa: BLE001
            LAST_ERR[tag] = f"{type(e).__name__}: {str(e)[:120]} {url[:110]}"
            time.sleep(1.5)
    return None


def f(x):
    try:
        return float(x)
    except Exception:  # noqa: BLE001
        return None


def _iso_ms(s):
    import datetime as dt
    s = s.replace("Z", "+00:00")
    return int(dt.datetime.fromisoformat(s).timestamp() * 1000)


class Market:
    """markets() -> [{"s", "base", "quote", "mult"}]; tickers() -> {s: (bid, ask, qvol in quote ccy)};
    trades(m) -> [(ts_ms, side, price, qty_base)]. qty is in base units (contracts x mult on perps)."""
    name = "?"
    rps = 5.0
    fee = 0.001
    test = ""

    def markets(self):
        return []

    def tickers(self):
        return {}

    def trades(self, m):
        return []


# ------------------------------------------------------------------ Binance
class BinanceSpot(Market):
    name, rps, fee, test = "binance_spot", 3.0, 0.001, "BTCUSDT"
    host, info, tick, path = "https://api.binance.com", "/api/v3/exchangeInfo", "/api/v3/ticker/24hr", "/api/v3/trades"

    def markets(self):
        d = get(self.host + self.info, tag=self.name) or {}
        out = []
        for s in d.get("symbols") or []:
            if s.get("status") not in ("TRADING", "1", "ENABLED", None): continue
            if s.get("contractType") not in (None, "PERPETUAL"): continue
            out.append({"s": s["symbol"], "base": s.get("baseAsset"), "quote": s.get("quoteAsset"), "mult": 1.0})
        return out

    def tickers(self):
        d = get(self.host + self.tick, tag=self.name)
        out = {x["symbol"]: (f(x.get("bidPrice")), f(x.get("askPrice")), f(x.get("quoteVolume"))) for x in d or [] if isinstance(x, dict)}
        if self.name == "binance_perp":   # futures 24hr has no bid/ask
            b = get(self.host + "/fapi/v1/ticker/bookTicker", tag=self.name) or []
            for x in b:
                if x.get("symbol") in out:
                    out[x["symbol"]] = (f(x.get("bidPrice")), f(x.get("askPrice")), out[x["symbol"]][2])
        return out

    def trades(self, m):
        d = get(self.host + self.path, {"symbol": m["s"], "limit": 1000}, tag=self.name)
        return [(int(x["time"]), -1 if x.get("isBuyerMaker") else 1, f(x["price"]), f(x["qty"])) for x in d or [] if isinstance(x, dict)]


class BinancePerp(BinanceSpot):
    name, rps, fee = "binance_perp", 5.0, 0.0005
    host, info, tick, path = "https://fapi.binance.com", "/fapi/v1/exchangeInfo", "/fapi/v1/ticker/24hr", "/fapi/v1/trades"


class MexcSpot(BinanceSpot):
    name, rps, fee = "mexc_spot", 6.0, 0.0005
    host = "https://api.mexc.com"


# ------------------------------------------------------------------ Bybit
class BybitSpot(Market):
    name, rps, fee, test, cat, lim = "bybit_spot", 8.0, 0.001, "BTCUSDT", "spot", 60

    def markets(self):
        out, cur = [], ""
        for _ in range(10):
            d = get("https://api.bybit.com/v5/market/instruments-info", {"category": self.cat, "limit": 1000, **({"cursor": cur} if cur else {})}, tag=self.name) or {}
            res = d.get("result") or {}
            for it in res.get("list") or []:
                if it.get("status") != "Trading": continue
                if self.cat == "linear" and it.get("contractType") != "LinearPerpetual": continue
                out.append({"s": it["symbol"], "base": it.get("baseCoin"), "quote": it.get("quoteCoin"), "mult": 1.0})
            cur = res.get("nextPageCursor") or ""
            if not cur: break
        return out

    def tickers(self):
        d = get("https://api.bybit.com/v5/market/tickers", {"category": self.cat}, tag=self.name) or {}
        return {x["symbol"]: (f(x.get("bid1Price")), f(x.get("ask1Price")), f(x.get("turnover24h"))) for x in (d.get("result") or {}).get("list") or []}

    def trades(self, m):
        d = get("https://api.bybit.com/v5/market/recent-trade", {"category": self.cat, "symbol": m["s"], "limit": self.lim}, tag=self.name) or {}
        return [(int(x["time"]), 1 if x.get("side") == "Buy" else -1, f(x["price"]), f(x["size"])) for x in (d.get("result") or {}).get("list") or []]


class BybitPerp(BybitSpot):
    name, fee, cat, lim = "bybit_perp", 0.00055, "linear", 1000


# ------------------------------------------------------------------ OKX
class OkxSpot(Market):
    name, rps, fee, test, typ = "okx_spot", 8.0, 0.001, "BTC-USDT", "SPOT"

    def markets(self):
        d = get("https://www.okx.com/api/v5/public/instruments", {"instType": self.typ}, tag=self.name) or {}
        out = []
        for x in d.get("data") or []:
            if x.get("state") != "live": continue
            if self.typ == "SWAP":
                if x.get("ctType") != "linear": continue
                fam = (x.get("instFamily") or x.get("uly") or "-").split("-")
                out.append({"s": x["instId"], "base": fam[0], "quote": x.get("settleCcy") or fam[-1], "mult": f(x.get("ctVal")) or 1.0})
            else:
                out.append({"s": x["instId"], "base": x.get("baseCcy"), "quote": x.get("quoteCcy"), "mult": 1.0})
        return out

    def tickers(self):
        d = get("https://www.okx.com/api/v5/market/tickers", {"instType": self.typ}, tag=self.name) or {}
        out = {}
        for x in d.get("data") or []:
            qv = f(x.get("volCcy24h"))
            if self.typ == "SWAP" and qv is not None:   # swap volCcy24h is in base coin
                qv = qv * (f(x.get("last")) or 0)
            out[x["instId"]] = (f(x.get("bidPx")), f(x.get("askPx")), qv)
        return out

    def trades(self, m):
        d = get("https://www.okx.com/api/v5/market/trades", {"instId": m["s"], "limit": 500}, tag=self.name) or {}
        return [(int(x["ts"]), 1 if x.get("side") == "buy" else -1, f(x["px"]), (f(x["sz"]) or 0) * m["mult"]) for x in d.get("data") or []]


class OkxPerp(OkxSpot):
    name, fee, test, typ = "okx_perp", 0.0005, "BTC-USDT-SWAP", "SWAP"


# ------------------------------------------------------------------ Gate
class GateSpot(Market):
    name, rps, fee, test = "gate_spot", 8.0, 0.001, "BTC_USDT"

    def markets(self):
        d = get("https://api.gateio.ws/api/v4/spot/currency_pairs", tag=self.name) or []
        return [{"s": x["id"], "base": x.get("base"), "quote": x.get("quote"), "mult": 1.0} for x in d if isinstance(x, dict) and x.get("trade_status") == "tradable"]

    def tickers(self):
        d = get("https://api.gateio.ws/api/v4/spot/tickers", tag=self.name) or []
        return {x["currency_pair"]: (f(x.get("highest_bid")), f(x.get("lowest_ask")), f(x.get("quote_volume"))) for x in d if isinstance(x, dict)}

    def trades(self, m):
        d = get("https://api.gateio.ws/api/v4/spot/trades", {"currency_pair": m["s"], "limit": 1000}, tag=self.name) or []
        return [(int(float(x.get("create_time_ms") or float(x["create_time"]) * 1000)), 1 if x.get("side") == "buy" else -1, f(x["price"]), f(x["amount"]))
                for x in d if isinstance(x, dict)]


class GatePerp(Market):
    name, rps, fee, test = "gate_perp", 8.0, 0.0005, "BTC_USDT"

    def markets(self):
        d = get("https://api.gateio.ws/api/v4/futures/usdt/contracts", tag=self.name) or []
        return [{"s": x["name"], "base": x["name"].split("_")[0], "quote": "USDT", "mult": f(x.get("quanto_multiplier")) or 1.0}
                for x in d if isinstance(x, dict) and not x.get("in_delisting")]

    def tickers(self):
        d = get("https://api.gateio.ws/api/v4/futures/usdt/tickers", tag=self.name) or []
        return {x["contract"]: (f(x.get("highest_bid")), f(x.get("lowest_ask")), f(x.get("volume_24h_quote") or x.get("volume_24h_settle"))) for x in d if isinstance(x, dict)}

    def trades(self, m):
        d = get("https://api.gateio.ws/api/v4/futures/usdt/trades", {"contract": m["s"], "limit": 1000}, tag=self.name) or []
        out = []
        for x in d:
            if not isinstance(x, dict): continue
            sz = f(x.get("size")) or 0
            # futures create_time_ms is SECONDS with 3 decimals (e.g. 1796685189.123), unlike spot's ms string
            ts = f(x.get("create_time_ms")) or f(x.get("create_time")) or 0
            out.append((int(round(ts * 1000)) if ts < 1e11 else int(ts), 1 if sz > 0 else -1, f(x["price"]), abs(sz) * m["mult"]))
        return out


# ------------------------------------------------------------------ Bitget
class BitgetSpot(Market):
    name, rps, fee, test = "bitget_spot", 8.0, 0.001, "BTCUSDT"

    def markets(self):
        d = get("https://api.bitget.com/api/v2/spot/public/symbols", tag=self.name) or {}
        return [{"s": x["symbol"], "base": x.get("baseCoin"), "quote": x.get("quoteCoin"), "mult": 1.0} for x in d.get("data") or [] if x.get("status") == "online"]

    def tickers(self):
        d = get("https://api.bitget.com/api/v2/spot/market/tickers", tag=self.name) or {}
        return {x["symbol"]: (f(x.get("bidPr")), f(x.get("askPr")), f(x.get("quoteVolume"))) for x in d.get("data") or []}

    def trades(self, m):
        d = get("https://api.bitget.com/api/v2/spot/market/fills", {"symbol": m["s"], "limit": 500}, tag=self.name) or {}
        return [(int(x["ts"]), 1 if str(x.get("side")).lower() == "buy" else -1, f(x["price"]), f(x["size"])) for x in d.get("data") or []]


class BitgetPerp(Market):
    name, rps, fee, test, pt = "bitget_perp", 8.0, 0.0006, "BTCUSDT", "USDT-FUTURES"

    def markets(self):
        d = get("https://api.bitget.com/api/v2/mix/market/contracts", {"productType": self.pt}, tag=self.name) or {}
        return [{"s": x["symbol"], "base": x.get("baseCoin"), "quote": x.get("quoteCoin"), "mult": 1.0} for x in d.get("data") or [] if x.get("symbolStatus") in ("normal", None)]

    def tickers(self):
        d = get("https://api.bitget.com/api/v2/mix/market/tickers", {"productType": self.pt}, tag=self.name) or {}
        return {x["symbol"]: (f(x.get("bidPr")), f(x.get("askPr")), f(x.get("quoteVolume") or x.get("usdtVolume"))) for x in d.get("data") or []}

    def trades(self, m):
        d = get("https://api.bitget.com/api/v2/mix/market/fills", {"symbol": m["s"], "productType": self.pt, "limit": 100}, tag=self.name) or {}
        return [(int(x["ts"]), 1 if str(x.get("side")).lower() == "buy" else -1, f(x["price"]), f(x["size"])) for x in d.get("data") or []]


# ------------------------------------------------------------------ KuCoin
class KucoinSpot(Market):
    name, rps, fee, test = "kucoin_spot", 8.0, 0.001, "BTC-USDT"

    def markets(self):
        d = get("https://api.kucoin.com/api/v2/symbols", tag=self.name) or {}
        return [{"s": x["symbol"], "base": x.get("baseCurrency"), "quote": x.get("quoteCurrency"), "mult": 1.0} for x in d.get("data") or [] if x.get("enableTrading")]

    def tickers(self):
        d = get("https://api.kucoin.com/api/v1/market/allTickers", tag=self.name) or {}
        return {x["symbol"]: (f(x.get("buy")), f(x.get("sell")), f(x.get("volValue"))) for x in (d.get("data") or {}).get("ticker") or []}

    def trades(self, m):
        d = get("https://api.kucoin.com/api/v1/market/histories", {"symbol": m["s"]}, tag=self.name) or {}
        return [(int(x["time"]) // 1_000_000, 1 if x.get("side") == "buy" else -1, f(x["price"]), f(x["size"])) for x in d.get("data") or []]


class KucoinPerp(Market):
    name, rps, fee, test = "kucoin_perp", 6.0, 0.0006, "XBTUSDTM"

    def markets(self):
        d = get("https://api-futures.kucoin.com/api/v1/contracts/active", tag=self.name) or {}
        self._qv = {}
        out = []
        for x in d.get("data") or []:
            if not str(x.get("symbol", "")).endswith("USDTM") or x.get("status") not in ("Open", None): continue
            b = x.get("baseCurrency"); b = "BTC" if b == "XBT" else b
            out.append({"s": x["symbol"], "base": b, "quote": "USDT", "mult": f(x.get("multiplier")) or 1.0})
            self._qv[x["symbol"]] = (None, None, f(x.get("turnoverOf24h")))
        return out

    def tickers(self):
        return getattr(self, "_qv", {})

    def trades(self, m):
        d = get("https://api-futures.kucoin.com/api/v1/trade/history", {"symbol": m["s"]}, tag=self.name) or {}
        return [(int(x["ts"]) // 1_000_000, 1 if x.get("side") == "buy" else -1, f(x["price"]), (f(x["size"]) or 0) * m["mult"]) for x in d.get("data") or []]


# ------------------------------------------------------------------ MEXC perp
class MexcPerp(Market):
    name, rps, fee, test = "mexc_perp", 6.0, 0.0002, "BTC_USDT"

    def markets(self):
        d = get("https://contract.mexc.com/api/v1/contract/detail", tag=self.name) or {}
        return [{"s": x["symbol"], "base": x.get("baseCoin"), "quote": x.get("quoteCoin"), "mult": f(x.get("contractSize")) or 1.0}
                for x in d.get("data") or [] if str(x.get("symbol", "")).endswith("_USDT") and x.get("state") in (0, None)]

    def tickers(self):
        d = get("https://contract.mexc.com/api/v1/contract/ticker", tag=self.name) or {}
        return {x["symbol"]: (f(x.get("bid1")), f(x.get("ask1")), f(x.get("amount24"))) for x in d.get("data") or [] if isinstance(x, dict)}

    def trades(self, m):
        d = get(f"https://contract.mexc.com/api/v1/contract/deals/{m['s']}", {"limit": 100}, tag=self.name) or {}
        rows = d.get("data") or []
        if isinstance(rows, dict):
            rows = rows.get("resultList") or []
        return [(int(x["t"]), 1 if int(x.get("T", 0)) == 1 else -1, f(x["p"]), (f(x["v"]) or 0) * m["mult"]) for x in rows if isinstance(x, dict)]


# ------------------------------------------------------------------ Upbit / Bithumb (KRW)
class Upbit(Market):
    name, rps, fee, test, host = "upbit_spot", 7.0, 0.0005, "KRW-BTC", "https://api.upbit.com"

    def markets(self):
        d = get(self.host + "/v1/market/all", tag=self.name) or []
        out = []
        for x in d:
            q, b = (x.get("market") or "-").split("-", 1)
            if q in ("KRW", "USDT"):
                out.append({"s": x["market"], "base": b, "quote": q, "mult": 1.0})
        return out

    def tickers(self):
        ms = [m["s"] for m in self.markets()]
        out = {}
        for i in range(0, len(ms), 100):
            d = get(self.host + "/v1/ticker", {"markets": ",".join(ms[i:i + 100])}, tag=self.name) or []
            for x in d:
                out[x["market"]] = (None, None, f(x.get("acc_trade_price_24h")))
            time.sleep(0.2)
        return out

    def trades(self, m):
        d = get(self.host + "/v1/trades/ticks", {"market": m["s"], "count": 500}, tag=self.name) or []
        return [(int(x["timestamp"]), 1 if x.get("ask_bid") == "BID" else -1, f(x["trade_price"]), f(x["trade_volume"])) for x in d if isinstance(x, dict)]


class Bithumb(Upbit):
    name, fee, host = "bithumb_spot", 0.0004, "https://api.bithumb.com"


# ------------------------------------------------------------------ Coinbase / Kraken / HTX
class Coinbase(Market):
    name, rps, fee, test = "coinbase_spot", 5.0, 0.006, "BTC-USD"

    def markets(self):
        d = get("https://api.exchange.coinbase.com/products", tag=self.name) or []
        return [{"s": x["id"], "base": x.get("base_currency"), "quote": x.get("quote_currency"), "mult": 1.0}
                for x in d if isinstance(x, dict) and x.get("status") == "online" and not x.get("trading_disabled")]

    def trades(self, m):
        d = get(f"https://api.exchange.coinbase.com/products/{m['s']}/trades", {"limit": 1000}, tag=self.name) or []
        # Coinbase 'side' is the MAKER's side: a 'sell' maker means the taker bought
        return [(_iso_ms(x["time"]), 1 if x.get("side") == "sell" else -1, f(x["price"]), f(x["size"])) for x in d if isinstance(x, dict)]


class Kraken(Market):
    name, rps, fee, test = "kraken_spot", 0.9, 0.004, "XXBTZUSD"

    def markets(self):
        d = get("https://api.kraken.com/0/public/AssetPairs", tag=self.name) or {}
        out = []
        for k, x in (d.get("result") or {}).items():
            ws = x.get("wsname") or ""
            if "/" not in ws or x.get("status", "online") != "online": continue
            b, q = ws.split("/")
            out.append({"s": k, "base": {"XBT": "BTC", "XDG": "DOGE"}.get(b, b), "quote": q, "mult": 1.0})
        return out

    def tickers(self):
        d = get("https://api.kraken.com/0/public/Ticker", tag=self.name) or {}
        out = {}
        for k, x in (d.get("result") or {}).items():
            try:
                last = f(x["c"][0]); out[k] = (f(x["b"][0]), f(x["a"][0]), (f(x["v"][1]) or 0) * (last or 0))
            except Exception:  # noqa: BLE001
                pass
        return out

    def trades(self, m):
        d = get("https://api.kraken.com/0/public/Trades", {"pair": m["s"], "count": 1000}, tag=self.name) or {}
        res = d.get("result") or {}
        rows = next((v for k, v in res.items() if k != "last"), [])
        return [(int(float(x[2]) * 1000), 1 if x[3] == "b" else -1, f(x[0]), f(x[1])) for x in rows]


class Htx(Market):
    name, rps, fee, test = "htx_spot", 6.0, 0.002, "btcusdt"

    def markets(self):
        d = get("https://api.huobi.pro/v1/common/symbols", tag=self.name) or {}
        return [{"s": x["symbol"], "base": str(x.get("base-currency", "")).upper(), "quote": str(x.get("quote-currency", "")).upper(), "mult": 1.0}
                for x in d.get("data") or [] if x.get("state") == "online"]

    def tickers(self):
        d = get("https://api.huobi.pro/market/tickers", tag=self.name) or {}
        return {x["symbol"]: (f(x.get("bid")), f(x.get("ask")), f(x.get("vol"))) for x in d.get("data") or []}

    def trades(self, m):
        d = get("https://api.huobi.pro/market/history/trade", {"symbol": m["s"], "size": 2000}, tag=self.name) or {}
        out = []
        for blk in d.get("data") or []:
            for x in blk.get("data") or []:
                out.append((int(x["ts"]), 1 if x.get("direction") == "buy" else -1, f(x["price"]), f(x["amount"])))
        return out


ALL = [BinanceSpot(), BinancePerp(), BybitSpot(), BybitPerp(), OkxSpot(), OkxPerp(), GateSpot(), GatePerp(),
       BitgetSpot(), BitgetPerp(), KucoinSpot(), KucoinPerp(), MexcSpot(), MexcPerp(), Upbit(), Bithumb(),
       Coinbase(), Kraken(), Htx()]
REG = {m.name: m for m in ALL}


def krw_usd():
    d = get("https://api.upbit.com/v1/ticker", {"markets": "KRW-USDT"}, tag="fx") or []
    try:
        return 1.0 / float(d[0]["trade_price"])
    except Exception:  # noqa: BLE001
        return 1.0 / 1400.0   # fallback, printed


def usd_factor(quote, krw):
    q = (quote or "").upper()
    if q in STABLE: return 1.0
    if q == "KRW": return krw
    return None


def probe(names):
    krw = krw_usd()
    print(f"KRW->USD {krw:.6f}")
    for n in names:
        v = REG[n]
        t0 = time.time()
        ms = v.markets()
        tk = v.tickers()
        keep = [m for m in ms if usd_factor(m["quote"], krw)]
        sym = next((m for m in keep if m["s"] == v.test), keep[0] if keep else None)
        tr = sorted(v.trades(sym)) if sym else []
        buys = sum(1 for x in tr if x[1] > 0)
        span = (tr[-1][0] - tr[0][0]) / 1000 if len(tr) > 1 else 0
        tks = tk.get(sym["s"]) if sym else None
        print(f"{n:14s} markets {len(ms):5d} usd-quoted {len(keep):5d} tickers {len(tk):5d} | test {sym['s'] if sym else None} "
              f"trades {len(tr)} buys {buys} span {span:.0f}s ticker {tks} ({time.time() - t0:.1f}s)")
        for x in tr[-2:]:
            print(f"    {x}")
        if not tr or not ms:
            print(f"    !! {LAST_ERR.get(n)}")
        sys.stdout.flush()


def run_market(v, out_path, done, lock, krw, min_qvol, max_per, stats):
    try:
        ms = v.markets()
        tk = v.tickers()
    except Exception as e:  # noqa: BLE001
        print(f"{v.name}: markets failed {e} {LAST_ERR.get(v.name)}", flush=True); return
    rows = []
    for m in ms:
        u = usd_factor(m["quote"], krw)
        if not u or (v.name, m["s"]) in done: continue
        bid, ask, qv = tk.get(m["s"], (None, None, None))
        qv_usd = qv * u if qv is not None else None
        if min_qvol and qv_usd is not None and qv_usd < min_qvol: continue
        rows.append((m, bid, ask, qv_usd, u))
    rows.sort(key=lambda r: -(r[3] or 0))
    if max_per: rows = rows[:max_per]
    print(f"{v.name}: {len(ms)} markets, {len(rows)} to fetch (tickers {len(tk)})", flush=True)
    gap = 1.0 / v.rps
    n_ok = n_empty = 0
    t_last = 0.0
    for i, (m, bid, ask, qv_usd, u) in enumerate(rows):
        w = gap - (time.time() - t_last)
        if w > 0: time.sleep(w)
        t_last = time.time()
        try:
            tr = v.trades(m)
        except Exception as e:  # noqa: BLE001
            LAST_ERR[v.name] = f"parse {type(e).__name__}: {e}"; tr = []
        tr = sorted((x[0] * 1000 if 1e9 <= x[0] < 1e11 else x[0], x[1], x[2], x[3]) for x in tr if x[2] and x[3] is not None)  # any s-stamp -> ms
        if not tr:
            n_empty += 1
        else:
            n_ok += 1
        rec = {"v": v.name, "s": m["s"], "base": m["base"], "quote": m["quote"], "usd": u, "bid": bid, "ask": ask,
               "qv_usd": qv_usd, "at": round(time.time(), 1), "fee": v.fee,
               "t": [x[0] for x in tr], "side": [x[1] for x in tr], "p": [x[2] for x in tr], "q": [x[3] for x in tr]}
        with lock:
            with gzip.open(out_path, "at") as fh:
                fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
        if (i + 1) % 200 == 0:
            print(f"{v.name}: {i + 1}/{len(rows)} ok {n_ok} empty {n_empty}", flush=True)
    stats[v.name] = (len(rows), n_ok, n_empty)
    print(f"{v.name}: DONE {len(rows)} fetched, {n_ok} with trades, {n_empty} empty; last error {LAST_ERR.get(v.name)}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default="/tmp/cw/tapes.jsonl.gz")
    ap.add_argument("--min-qvol", type=float, default=0.0, help="skip symbols under this 24 h USD volume (when known)")
    ap.add_argument("--max-per", type=int, default=0, help="at most N symbols per market (largest volume first)")
    a = ap.parse_args()
    names = [x for x in a.only.split(",") if x] or list(REG)
    bad = [n for n in names if n not in REG]
    if bad:
        sys.exit(f"unknown market(s) {bad}; known: {','.join(REG)}")
    if a.probe:
        probe(names); return
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    done = set()
    if os.path.exists(a.out):
        try:
            with gzip.open(a.out, "rt") as fh:
                for ln in fh:
                    try:
                        r = json.loads(ln)
                        if r.get("t"): done.add((r["v"], r["s"]))   # empty tapes are retried on resume
                    except Exception:  # noqa: BLE001
                        pass
        except (EOFError, OSError):
            pass   # a cut-off last gzip member: lines read so far are kept
    krw = krw_usd()
    print(f"start {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())} UTC, {len(names)} markets, resume skips {len(done)}, KRW->USD {krw:.6f}", flush=True)
    lock, stats, th = threading.Lock(), {}, []
    for n in names:
        t = threading.Thread(target=run_market, args=(REG[n], a.out, done, lock, krw, a.min_qvol, a.max_per, stats), daemon=True)
        t.start(); th.append(t)
    for t in th:
        t.join()
    print("ALL DONE " + " ".join(f"{k}={v[1]}/{v[0]}" for k, v in sorted(stats.items())), flush=True)


if __name__ == "__main__":
    main()
