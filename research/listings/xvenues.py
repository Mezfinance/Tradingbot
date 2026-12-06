"""Venue adapters for the Strategy 1 expansion run (s1_expand.sh): every exchange whose public API gives a market list
and historical candles. One adapter per venue; the chain scripts only call the four methods below, and the probe
(s1_probe_extra.py) decides which venues are usable (cex/venues_ok.json), so a wrong guess about an API costs that
venue only, never the run.

  markets()                 -> [{"base", "quote", "symbol", "listed_ts" (optional, exact listing time)}]
  candles(sym, iv, a, b)    -> [(ts_s, close)] for iv in {"1d", "1h"}, a..b in seconds (any order, may be partial)
  first_day(sym)            -> ts of the first daily candle since START (default: forward windows of candles)
  hour_of(sym, day)         -> ts of the first hourly candle in day-1d..day+2d (default: from candles)

kind "spot" = a spot listing source; kind "perp" = a perp-listing source (events named <venue>, e.g. binance_perp).
Everything fails soft: None / [] on any error. Delisted markets are missing on almost every venue (current lists)."""
from __future__ import annotations
import datetime as dt, time
import httpx
from s1env import CA

START = 1704067200          # 2024-01-01: anything trading before then is an old listing
H, D = 3600, 86400
QUOTES = {"USDT", "USDC", "USD", "KRW", "EUR", "TRY", "IDR", "THB", "INR", "JPY", "FDUSD"}
_c = httpx.Client(timeout=30, verify=CA, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 (research)"})
LAST_ERROR: dict[str, str] = {}
LAST_BODY: dict[str, str] = {}  # tag -> status, url, first 300 chars of the last response (probe diagnostics)


def get(url, params=None, post=None, tag="?"):
    for a in range(4):
        try:
            r = _c.post(url, json=post) if post is not None else _c.get(url, params=params)
            if r.status_code == 429:
                time.sleep(2 * (a + 1)); continue
            LAST_BODY[tag] = f"{r.status_code} {str(r.url)[:160]} -> {r.text[:300]!r}"
            if r.status_code != 200:
                LAST_ERROR[tag] = f"HTTP {r.status_code} {url[:80]} {r.text[:160]!r}"
                return None
            return r.json()
        except Exception as e:  # noqa: BLE001
            LAST_ERROR[tag] = f"{type(e).__name__}: {str(e)[:120]}"
            time.sleep(1.5)
    return None


def _iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc(s, fmt="%Y-%m-%dT%H:%M:%S"):
    return dt.datetime.strptime(s[:19], fmt).replace(tzinfo=dt.timezone.utc).timestamp()


def _f(x):
    try:
        return float(x)
    except Exception:  # noqa: BLE001
        return None


def norm_base(b: str) -> str:
    b = (b or "").upper()
    return {"XBT": "BTC", "XXBT": "BTC", "XDG": "DOGE", "XETH": "ETH"}.get(b, b)


class Venue:
    name = "?"
    kind = "spot"
    test_symbol = ""         # a pair that traded through 2025-06, used by the probe
    precise = False          # markets() gives exact listing times (no first_day / hour fix needed)
    span_d = {"1d": 300, "1h": 300 / 24}   # window length per call, days

    def markets(self) -> list[dict]:
        return []

    def _candles(self, sym, iv, a, b) -> list:    # one call, a..b within span
        return []

    def candles(self, sym, iv, a, b):
        a, b = int(min(a, b)), int(max(a, b))
        step = int(self.span_d[iv] * D)
        out = []
        for s in range(a, b, step):
            out += self._candles(sym, iv, s, min(b, s + step)) or []
            time.sleep(0.08)
        return sorted({(int(t), p) for t, p in out if p is not None and a - 2 * H <= t <= b + 2 * H})

    def first_day(self, sym):
        t = START
        span = int(self.span_d["1d"] * D)
        while t < time.time():
            e = int(min(t + span, time.time()))   # never ask for a window ending in the future
            rows = [r for r in (self._candles(sym, "1d", t, e) or []) if t - 2 * D <= r[0] <= e + 2 * D]
            time.sleep(0.08)
            if rows:
                return min(r[0] for r in rows)
            t += span
        return None

    def hour_of(self, sym, day):
        rows = self.candles(sym, "1h", day - D, day + 2 * D)
        return min((t for t, _ in rows), default=None)


def _rows(rows, ti, ci, ms=False):
    out = []
    for r in rows or []:
        try:
            t = int(float(r[ti])); t = t // 1000 if t > 10 ** 11 else t   # ms or s, whatever the venue sends
            out.append((t, _f(r[ci])))
        except Exception:  # noqa: BLE001
            pass
    return out


# ---------------------------------------------------------------- spot venues
class Bithumb(Venue):  # Upbit-compatible v1 API (KRW)
    name, test_symbol = "bithumb", "KRW-BTC"
    host = "https://api.bithumb.com"

    def markets(self):
        d = get(f"{self.host}/v1/market/all", tag=self.name) or []
        return [{"base": m["market"].split("-")[1], "quote": m["market"].split("-")[0], "symbol": m["market"]}
                for m in d if isinstance(m, dict) and m.get("market", "").startswith("KRW-")]

    def _page(self, sym, iv, to, n=200):
        path = "candles/days" if iv == "1d" else "candles/minutes/60"
        # 'to' is read as Korea time (UTC+9): probe 3 asked to=06:00 and got candles up to 20:00 UTC the day before
        d = get(f"{self.host}/v1/{path}", {"market": sym, "count": n, "to": _iso(to + 9 * H).replace("T", " ").replace("Z", "")}, tag=self.name)
        return [(_utc(x["candle_date_time_utc"]), _f(x.get("trade_price"))) for x in (d if isinstance(d, list) else [])]

    def candles(self, sym, iv, a, b):
        out, to = [], int(max(a, b))
        for _ in range(12):
            rows = self._page(sym, iv, to)
            out += rows
            if len(rows) < 200 or min(t for t, _ in rows) <= min(a, b): break
            to = min(t for t, _ in rows); time.sleep(0.1)
        return sorted({x for x in out if min(a, b) - 2 * H <= x[0] <= max(a, b) + 2 * H})

    def first_day(self, sym):
        to, first = time.time(), None
        for _ in range(6):
            rows = self._page(sym, "1d", to)
            if not rows: break
            first = min(t for t, _ in rows)
            if len(rows) < 200: break
            to = first; time.sleep(0.1)
        return first


class BybitSpot(Venue):
    name, test_symbol = "bybit", "BTCUSDT"
    cat, ivs = "spot", {"1d": "D", "1h": "60"}
    span_d = {"1d": 900, "1h": 900 / 24}

    def markets(self):
        out, cursor = [], ""
        for _ in range(10):
            d = get("https://api.bybit.com/v5/market/instruments-info", {"category": self.cat, "limit": 1000, **({"cursor": cursor} if cursor else {})}, tag=self.name) or {}
            res = d.get("result") or {}
            for it in res.get("list") or []:
                row = {"base": it.get("baseCoin"), "quote": it.get("quoteCoin"), "symbol": it.get("symbol")}
                if self.cat == "linear":
                    if it.get("contractType") != "LinearPerpetual": continue
                    row["listed_ts"] = int(it.get("launchTime") or 0) / 1000 or None
                out.append(row)
            cursor = res.get("nextPageCursor") or ""
            if not cursor: break
        return out

    def _candles(self, sym, iv, a, b):
        d = get("https://api.bybit.com/v5/market/kline", {"category": self.cat, "symbol": sym, "interval": self.ivs[iv],
                                                          "start": a * 1000, "end": b * 1000, "limit": 1000}, tag=self.name) or {}
        return _rows((d.get("result") or {}).get("list"), 0, 4, ms=True)


class KuCoin(Venue):
    name, test_symbol = "kucoin", "BTC-USDT"
    span_d = {"1d": 1400, "1h": 1400 / 24}

    def markets(self):
        d = get("https://api.kucoin.com/api/v2/symbols", tag=self.name) or {}
        return [{"base": x["baseCurrency"], "quote": x["quoteCurrency"], "symbol": x["symbol"]} for x in d.get("data") or []]

    def _candles(self, sym, iv, a, b):
        d = get("https://api.kucoin.com/api/v1/market/candles", {"symbol": sym, "type": "1day" if iv == "1d" else "1hour", "startAt": a, "endAt": b}, tag=self.name) or {}
        return _rows(d.get("data"), 0, 2)


class BinanceClone(Venue):
    """Binance-style /api/v3/exchangeInfo + /api/v3/klines (startTime/endTime ms, rows [open ms, o, h, l, c, ...])."""
    base_url, info, klines, ivs = "", "/api/v3/exchangeInfo", "/api/v3/klines", {"1d": "1d", "1h": "1h"}
    span_d = {"1d": 900, "1h": 900 / 24}
    perp_quote = None

    def markets(self):
        d = get(self.base_url + self.info, tag=self.name) or {}
        out = []
        for s in d.get("symbols") or []:
            if self.kind == "perp" and s.get("contractType") not in (None, "PERPETUAL"): continue
            row = {"base": s.get("baseAsset"), "quote": s.get("quoteAsset"), "symbol": s.get("symbol")}
            if s.get("onboardDate"): row["listed_ts"] = int(s["onboardDate"]) / 1000
            out.append(row)
        return out

    def _candles(self, sym, iv, a, b):
        d = get(self.base_url + self.klines, {"symbol": sym, "interval": self.ivs[iv], "startTime": a * 1000, "endTime": b * 1000, "limit": 1000}, tag=self.name)
        return _rows(d if isinstance(d, list) else [], 0, 4, ms=True)


class MEXC(BinanceClone):
    name, test_symbol, base_url, ivs = "mexc", "BTCUSDT", "https://api.mexc.com", {"1d": "1d", "1h": "60m"}


class Toobit(BinanceClone):
    name, test_symbol, base_url, info, klines = "toobit", "BTCUSDT", "https://api.toobit.com", "/api/v1/exchangeInfo", "/quote/v1/klines"



class WazirX(BinanceClone):
    name, test_symbol, base_url, info, klines = "wazirx", "btcinr", "https://api.wazirx.com", "/sapi/v1/exchangeInfo", "/sapi/v1/klines"
    span_d = {"1d": 1000, "1h": 1000 / 24}

    def _candles(self, sym, iv, a, b):   # times in seconds both ways
        d = get(self.base_url + self.klines, {"symbol": sym, "interval": iv, "startTime": int(a), "endTime": int(b), "limit": 1000}, tag=self.name)
        return [r for r in _rows(d if isinstance(d, list) else [], 0, 4) if a - 2 * H <= r[0] <= b + 2 * H]


class Kraken(Venue):
    """AssetPairs + Trades(since=0) = exact first trade. OHLC keeps only 720 recent candles, so hourly prices come
    from trade pages (capped)."""
    name, test_symbol, precise = "kraken", "XBTUSD", True

    def markets(self):
        d = get("https://api.kraken.com/0/public/AssetPairs", tag=self.name) or {}
        out = []
        for k, v in (d.get("result") or {}).items():
            ws = v.get("wsname") or ""
            if "/" not in ws or k.endswith(".d"): continue
            b, q = ws.split("/")
            out.append({"base": norm_base(b), "quote": norm_base(q), "symbol": k})
        return out

    def first_trade(self, sym):
        d = get("https://api.kraken.com/0/public/Trades", {"pair": sym, "since": 0, "count": 1}, tag=self.name) or {}
        for k, v in (d.get("result") or {}).items():
            if k != "last" and v:
                return float(v[0][2])
        return None

    def candles(self, sym, iv, a, b, max_pages=40):
        a, b = int(min(a, b)), int(max(a, b))
        since, by_bucket, step = a * 10 ** 9, {}, D if iv == "1d" else H
        for _ in range(max_pages):
            d = get("https://api.kraken.com/0/public/Trades", {"pair": sym, "since": since}, tag=self.name) or {}
            res = d.get("result") or {}
            rows = next((v for k, v in res.items() if k != "last"), [])
            if not rows: break
            for r in rows:
                t = float(r[2])
                if t > b: break
                by_bucket[int(t // step * step)] = float(r[0])
            if float(rows[-1][2]) > b or not res.get("last"): break
            since = res["last"]; time.sleep(1.0)
        return sorted(by_bucket.items())

    def first_day(self, sym):
        t = self.first_trade(sym); time.sleep(1.0)
        return t


class Korbit(Venue):
    name, test_symbol = "korbit", "btc_krw"
    span_d = {"1d": 190, "1h": 190 / 24}

    def markets(self):
        d = get("https://api.korbit.co.kr/v2/currencyPairs", tag=self.name) or {}
        return [{"base": x["symbol"].split("_")[0].upper(), "quote": "KRW", "symbol": x["symbol"]}
                for x in d.get("data") or [] if x.get("symbol", "").endswith("_krw")]

    def _candles(self, sym, iv, a, b):
        d = get("https://api.korbit.co.kr/v2/candles", {"symbol": sym, "interval": "1D" if iv == "1d" else "60", "start": a * 1000, "end": b * 1000, "limit": 200}, tag=self.name) or {}
        return [(int(x["timestamp"]) // 1000, _f(x.get("close"))) for x in d.get("data") or [] if isinstance(x, dict)]


class Coinone(Venue):
    """chart returns `size` candles ending at `timestamp`, newest first."""
    name, test_symbol = "coinone", "BTC"

    def markets(self):
        d = get("https://api.coinone.co.kr/public/v2/markets/KRW", tag=self.name) or {}
        return [{"base": x["target_currency"].upper(), "quote": "KRW", "symbol": x["target_currency"].upper()} for x in d.get("markets") or []]

    def _page(self, sym, iv, to):
        d = get(f"https://api.coinone.co.kr/public/v2/chart/KRW/{sym}", {"interval": "1d" if iv == "1d" else "1h", "timestamp": int(to * 1000), "size": 500}, tag=self.name) or {}
        return [(int(x["timestamp"]) // 1000, _f(x.get("close"))) for x in d.get("chart") or []]

    def candles(self, sym, iv, a, b):
        a, b, out, to = int(min(a, b)), int(max(a, b)), [], int(max(a, b))
        for _ in range(10):
            rows = self._page(sym, iv, to)
            out += rows
            if len(rows) < 500 or min(t for t, _ in rows) <= a: break
            to = min(t for t, _ in rows) - 1; time.sleep(0.1)
        return sorted({x for x in out if a - 2 * H <= x[0] <= b + 2 * H})

    def first_day(self, sym):
        to, first = time.time(), None
        for _ in range(4):
            rows = self._page(sym, "1d", to)
            if not rows: break
            first = min(t for t, _ in rows)
            if len(rows) < 500: break
            to = first - 1; time.sleep(0.1)
        return first


class HTX(Venue):
    """history/kline has no start time: only the latest `size` (<= 2000) candles. Daily covers ~5 years (first day
    ok); hourly covers ~83 days, so only recent listings get an hour."""
    name, test_symbol = "htx", "btcusdt"

    def markets(self):
        d = get("https://api.huobi.pro/v2/settings/common/symbols", tag=self.name) or {}
        return [{"base": x.get("bcdn") or x.get("bc", "").upper(), "quote": (x.get("qcdn") or x.get("qc", "")).upper(), "symbol": x.get("sc")}
                for x in d.get("data") or [] if x.get("state") in ("online", None)]

    def _latest(self, sym, iv):
        d = get("https://api.huobi.pro/market/history/kline", {"symbol": sym, "period": "1day" if iv == "1d" else "60min", "size": 2000}, tag=self.name) or {}
        return [(int(x["id"]), _f(x.get("close"))) for x in d.get("data") or []]

    def candles(self, sym, iv, a, b):
        return sorted(x for x in self._latest(sym, iv) if min(a, b) - 2 * H <= x[0] <= max(a, b) + 2 * H)

    def first_day(self, sym):
        rows = self._latest(sym, "1d")
        return min((t for t, _ in rows), default=None) if 0 < len(rows) < 2000 else None


class CryptoCom(Venue):
    name, test_symbol = "cryptocom", "BTC_USDT"
    span_d = {"1d": 290, "1h": 290 / 24}

    def markets(self):
        d = get("https://api.crypto.com/exchange/v1/public/get-instruments", tag=self.name) or {}
        return [{"base": x.get("base_ccy"), "quote": x.get("quote_ccy"), "symbol": x.get("symbol")}
                for x in (d.get("result") or {}).get("data") or [] if x.get("inst_type") == "CCY_PAIR"]

    def _candles(self, sym, iv, a, b):
        d = get("https://api.crypto.com/exchange/v1/public/get-candlestick", {"instrument_name": sym, "timeframe": "1D" if iv == "1d" else "1h",
                                                                             "start_ts": a * 1000, "end_ts": b * 1000, "count": 300}, tag=self.name) or {}
        return [(int(x["t"]) // 1000, _f(x.get("c"))) for x in (d.get("result") or {}).get("data") or []]


class Bitvavo(Venue):
    name, test_symbol = "bitvavo", "BTC-EUR"
    span_d = {"1d": 1400, "1h": 1400 / 24}

    def markets(self):
        d = get("https://api.bitvavo.com/v2/markets", tag=self.name) or []
        return [{"base": x["base"], "quote": x["quote"], "symbol": x["market"]} for x in d if isinstance(x, dict) and x.get("market")]

    def _candles(self, sym, iv, a, b):
        d = get(f"https://api.bitvavo.com/v2/{sym}/candles", {"interval": iv, "start": a * 1000, "end": b * 1000, "limit": 1440}, tag=self.name)
        return _rows(d if isinstance(d, list) else [], 0, 4, ms=True)


class Bitstamp(Venue):
    name, test_symbol = "bitstamp", "btcusd"
    span_d = {"1d": 990, "1h": 990 / 24}

    def markets(self):
        d = get("https://www.bitstamp.net/api/v2/trading-pairs-info/", tag=self.name) or []
        return [{"base": x["name"].split("/")[0], "quote": x["name"].split("/")[1], "symbol": x["url_symbol"]} for x in d if isinstance(x, dict) and "/" in x.get("name", "")]

    def _candles(self, sym, iv, a, b):
        d = get(f"https://www.bitstamp.net/api/v2/ohlc/{sym}/", {"step": D if iv == "1d" else H, "limit": 1000, "start": a, "end": b}, tag=self.name) or {}
        return [(int(x["timestamp"]), _f(x.get("close"))) for x in (d.get("data") or {}).get("ohlc") or []]


class Bitfinex(Venue):
    name, test_symbol = "bitfinex", "tBTCUSD"
    span_d = {"1d": 9000, "1h": 9000 / 24}

    def markets(self):
        d = get("https://api-pub.bitfinex.com/v2/conf/pub:list:pair:exchange", tag=self.name) or [[]]
        out = []
        for p in (d[0] if d and isinstance(d[0], list) else []):
            b, q = (p.split(":") if ":" in p else (p[:-3], p[-3:]))
            out.append({"base": norm_base(b), "quote": "USDT" if q == "UST" else q, "symbol": "t" + p})
        return out

    def _candles(self, sym, iv, a, b):
        d = get(f"https://api-pub.bitfinex.com/v2/candles/trade:{'1D' if iv == '1d' else '1h'}:{sym}/hist", {"start": a * 1000, "end": b * 1000, "limit": 10000, "sort": 1}, tag=self.name)
        return _rows(d if isinstance(d, list) else [], 0, 2, ms=True)


class Poloniex(Venue):
    name, test_symbol = "poloniex", "BTC_USDT"
    span_d = {"1d": 490, "1h": 490 / 24}

    def markets(self):
        d = get("https://api.poloniex.com/markets", tag=self.name) or []
        return [{"base": x.get("baseCurrencyName"), "quote": x.get("quoteCurrencyName"), "symbol": x.get("symbol"),
                 **({"listed_ts": int(x["tradableStartTime"]) / 1000} if x.get("tradableStartTime") else {})} for x in d if isinstance(x, dict)]

    def _candles(self, sym, iv, a, b):
        d = get(f"https://api.poloniex.com/markets/{sym}/candles", {"interval": "DAY_1" if iv == "1d" else "HOUR_1", "startTime": a * 1000, "endTime": b * 1000, "limit": 500}, tag=self.name)
        return _rows(d if isinstance(d, list) else [], 12, 3, ms=True)   # rows: [low, high, open, close, ..., ts at 12]


class BingX(Venue):
    name, test_symbol = "bingx", "BTC-USDT"
    span_d = {"1d": 450, "1h": 450 / 24}   # returns the latest `limit` (500) bars before endTime, so windows stay under 500 bars

    def markets(self):
        d = get("https://open-api.bingx.com/openApi/spot/v1/common/symbols", tag=self.name) or {}
        return [{"base": x["symbol"].split("-")[0], "quote": x["symbol"].split("-")[1], "symbol": x["symbol"]}
                for x in (d.get("data") or {}).get("symbols") or [] if "-" in x.get("symbol", "")]

    def _candles(self, sym, iv, a, b):
        p = {"symbol": sym, "interval": iv, "startTime": int(a) * 1000, "endTime": int(b) * 1000, "limit": 500, "timestamp": int(time.time() * 1000)}
        for path in ("/openApi/spot/v2/market/kline", "/openApi/market/his/v1/kline", "/openApi/spot/v1/market/kline"):
            d = get("https://open-api.bingx.com" + path, p, tag=self.name) or {}
            rows = _rows(d.get("data") if isinstance(d.get("data"), list) else [], 0, 4)
            rows = [r for r in rows if a - 2 * H <= r[0] <= b + 2 * H]
            if rows: return rows
        return []


class BitMart(Venue):
    name, test_symbol = "bitmart", "BTC_USDT"
    span_d = {"1d": 190, "1h": 190 / 24}

    def markets(self):
        d = {}
        for host in ("https://api-cloud.bitmart.com", "https://api-cloud-v2.bitmart.com"):
            d = get(host + "/spot/v1/symbols/details", tag=self.name) or {}
            if d: self.host = host; break
        return [{"base": x.get("base_currency"), "quote": x.get("quote_currency"), "symbol": x.get("symbol")} for x in (d.get("data") or {}).get("symbols") or []]

    def _candles(self, sym, iv, a, b):
        d = get(getattr(self, "host", "https://api-cloud.bitmart.com") + "/spot/quotation/v3/klines", {"symbol": sym, "step": 1440 if iv == "1d" else 60, "after": a, "before": b, "limit": 200}, tag=self.name) or {}
        return _rows(d.get("data") if isinstance(d.get("data"), list) else [], 0, 4)


class LBank(Venue):
    name, test_symbol = "lbank", "btc_usdt"
    span_d = {"1d": 1900, "1h": 1900 / 24}

    def markets(self):
        d = get("https://api.lbkex.com/v2/currencyPairs.do", tag=self.name) or {}
        return [{"base": p.split("_")[0].upper(), "quote": p.split("_")[1].upper(), "symbol": p} for p in d.get("data") or [] if "_" in p]

    def _candles(self, sym, iv, a, b):
        d = get("https://api.lbkex.com/v2/kline.do", {"symbol": sym, "size": 2000, "type": "day1" if iv == "1d" else "hour1", "time": a}, tag=self.name) or {}
        return [x for x in _rows(d.get("data") if isinstance(d.get("data"), list) else [], 0, 4) if x[0] <= b]


class WhiteBIT(Venue):
    name, test_symbol = "whitebit", "BTC_USDT"
    span_d = {"1d": 1400, "1h": 1400 / 24}

    def markets(self):
        d = get("https://whitebit.com/api/v4/public/markets", tag=self.name) or []
        return [{"base": x.get("stock"), "quote": x.get("money"), "symbol": x.get("name")} for x in d if isinstance(x, dict) and x.get("type", "spot") == "spot"]

    def _candles(self, sym, iv, a, b):
        d = get("https://whitebit.com/api/v1/public/kline", {"market": sym, "interval": iv, "start": a, "end": b, "limit": 1440}, tag=self.name) or {}
        return _rows(d.get("result") if isinstance(d.get("result"), list) else [], 0, 2)   # [ts, open, close, high, low, ...]


class Phemex(Venue):
    name, test_symbol = "phemex", "sBTCUSDT"
    span_d = {"1d": 990, "1h": 990 / 24}

    def markets(self):
        d = get("https://api.phemex.com/public/products", tag=self.name) or {}
        return [{"base": x.get("baseCurrency"), "quote": x.get("quoteCurrency"), "symbol": x.get("symbol")}
                for x in (d.get("data") or {}).get("products") or [] if x.get("type") == "Spot"]

    def _candles(self, sym, iv, a, b):
        d = get("https://api.phemex.com/exchange/public/md/v2/kline/list", {"symbol": sym, "resolution": D if iv == "1d" else H, "from": a, "to": b}, tag=self.name) or {}
        rows = ((d.get("data") or {}).get("rows")) or []
        return [(int(r[0]), _f(r[6]) / 1e8 if r[6] and _f(r[6]) > 1e6 else _f(r[6])) for r in rows if len(r) > 6]   # close in Ep units on old API


class TVHistory(Venue):
    """TradingView-style /history (s, t[], c[]) used by Indodax, Bitkub, BtcTurk."""
    hist_url, res = "", {"1d": "1D", "1h": "60"}
    span_d = {"1d": 900, "1h": 900 / 24}

    def _candles(self, sym, iv, a, b):
        d = get(self.hist_url, {"symbol": sym, "resolution": self.res[iv], "from": a, "to": b}, tag=self.name) or {}
        t, c = d.get("t") or [], d.get("c") or []
        return [(int(x), _f(y)) for x, y in zip(t, c)]


class Indodax(TVHistory):
    name, test_symbol, hist_url = "indodax", "BTCIDR", "https://indodax.com/tradingview/history_v2"

    def markets(self):
        d = get("https://indodax.com/api/pairs", tag=self.name) or []
        return [{"base": x.get("traded_currency", "").upper(), "quote": x.get("base_currency", "").upper(), "symbol": x.get("ticker_id", "").replace("_", "").upper()} for x in d if isinstance(x, dict)]

    def _candles(self, sym, iv, a, b):
        d = get(self.hist_url, {"symbol": sym, "tf": self.res[iv], "from": a, "to": b}, tag=self.name)
        return [(int(x["Time"]), _f(x.get("Close"))) for x in (d if isinstance(d, list) else []) if isinstance(x, dict)]


class Bitkub(TVHistory):
    name, test_symbol, hist_url = "bitkub", "BTC_THB", "https://api.bitkub.com/tradingview/history"

    def markets(self):
        d = get("https://api.bitkub.com/api/market/symbols", tag=self.name) or get("https://api.bitkub.com/api/v3/market/symbols", tag=self.name) or {}
        out = []
        for x in (d.get("result") if isinstance(d, dict) else None) or []:
            p = (x.get("symbol") or "").upper().split("_")
            if len(p) != 2: continue
            q, b = (p[0], p[1]) if p[0] == "THB" else (p[1], p[0])
            out.append({"base": b, "quote": q, "symbol": f"{b}_{q}"})
        return out


class BtcTurk(TVHistory):
    name, test_symbol, hist_url = "btcturk", "BTCUSDT", "https://graph-api.btcturk.com/v1/klines/history"

    def markets(self):
        d = get("https://api.btcturk.com/api/v2/server/exchangeinfo", tag=self.name) or {}
        return [{"base": x.get("numerator"), "quote": x.get("denominator"), "symbol": x.get("name")} for x in (d.get("data") or {}).get("symbols") or []]


class CoinDCX(Venue):
    name, test_symbol = "coindcx", "B-BTC_USDT"
    span_d = {"1d": 990, "1h": 990 / 24}

    def markets(self):
        d = get("https://api.coindcx.com/exchange/v1/markets_details", tag=self.name) or []
        return [{"base": x.get("target_currency_short_name"), "quote": x.get("base_currency_short_name"), "symbol": x.get("pair")} for x in d if isinstance(x, dict) and x.get("pair")]

    def _candles(self, sym, iv, a, b):
        d = get("https://public.coindcx.com/market_data/candles", {"pair": sym, "interval": iv, "startTime": a * 1000, "endTime": b * 1000, "limit": 1000}, tag=self.name)
        return [(int(x["time"]) // 1000, _f(x.get("close"))) for x in (d if isinstance(d, list) else []) if isinstance(x, dict)]


class XT(Venue):
    name, test_symbol = "xt", "btc_usdt"
    span_d = {"1d": 990, "1h": 990 / 24}

    def markets(self):
        d = get("https://sapi.xt.com/v4/public/symbol", tag=self.name) or {}
        return [{"base": x.get("baseCurrency", "").upper(), "quote": x.get("quoteCurrency", "").upper(), "symbol": x.get("symbol")}
                for x in (d.get("result") or {}).get("symbols") or []]

    def _candles(self, sym, iv, a, b):
        d = get("https://sapi.xt.com/v4/public/kline", {"symbol": sym, "interval": iv, "startTime": a * 1000, "endTime": b * 1000, "limit": 1000}, tag=self.name) or {}
        return [(int(x["t"]) // 1000, _f(x.get("c"))) for x in d.get("result") or [] if isinstance(x, dict)]


# ---------------------------------------------------------------- perp-listing sources (exact launch times)
class BinancePerp(BinanceClone):
    """exchangeInfo onboardDate for current perps, plus every USD-M symbol ever listed from the data.binance.vision
    S3 index (delisted included): first daily 1h-kline file = listing day, then the first 1h candle = listing hour."""
    name, kind, test_symbol, base_url, info, klines, precise = "binance_perp", "perp", "BTCUSDT", "https://fapi.binance.com", "/fapi/v1/exchangeInfo", "/fapi/v1/klines", True
    span_d = {"1d": 1400, "1h": 1400 / 24}
    S3 = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"

    def _s3(self, params):
        try:
            r = _c.get(self.S3, params=params)
            return r.text if r.status_code == 200 else ""
        except Exception as e:  # noqa: BLE001
            LAST_ERROR[self.name] = f"S3 {type(e).__name__}"
            return ""

    def markets(self, max_symbols=None):
        import re
        have = {m["symbol"]: m for m in super().markets()}
        syms, marker = [], None
        while True:
            x = self._s3({"delimiter": "/", "prefix": "data/futures/um/daily/klines/", "max-keys": 1000, **({"marker": marker} if marker else {})})
            got = re.findall(r"<Prefix>data/futures/um/daily/klines/([A-Z0-9]+)/</Prefix>", x)
            syms += got
            if "<IsTruncated>true" not in x or not got: break
            marker = f"data/futures/um/daily/klines/{got[-1]}/"
        out = list(have.values())
        for s in [s for s in syms if s.endswith("USDT") and s not in have][:max_symbols]:
            x = self._s3({"prefix": f"data/futures/um/daily/klines/{s}/1h/", "max-keys": 1})
            m = re.search(r"-1h-(\d{4}-\d{2}-\d{2})\.zip", x)
            if not m: continue
            day = _utc(m.group(1) + "T00:00:00")
            ts = day
            if day >= START:   # exact hour only matters inside the study window
                rows = self._candles(s, "1h", int(day), int(day + 2 * D))
                ts = min((t for t, _ in rows), default=day)
            out.append({"base": s[:-4], "quote": "USDT", "symbol": s, "listed_ts": ts, "delisted": bool(have)})
            time.sleep(0.05)
        return out


class AsterPerp(BinanceClone):
    name, kind, test_symbol, base_url, info, klines, precise = "aster_perp", "perp", "BTCUSDT", "https://fapi.asterdex.com", "/fapi/v1/exchangeInfo", "/fapi/v1/klines", True


class BybitPerp(BybitSpot):
    name, kind, cat, precise = "bybit_perp", "perp", "linear", True


class HyperliquidPerp(Venue):
    """Listing time = first funding entry; candleSnapshot keeps ~5,000 candles (1h ~ 208 days)."""
    name, kind, test_symbol, precise = "hyperliquid_perp", "perp", "BTC", True
    U = "https://api.hyperliquid.xyz/info"
    span_d = {"1d": 4900, "1h": 4900 / 24}

    def markets(self):
        d = get(self.U, post={"type": "meta"}, tag=self.name) or {}
        out = []
        for x in d.get("universe") or []:
            f = get(self.U, post={"type": "fundingHistory", "coin": x["name"], "startTime": 0}, tag=self.name) or []
            time.sleep(0.25)
            out.append({"base": x["name"][1:] if x["name"].startswith("k") and x["name"][1:].isupper() else x["name"], "quote": "USD",
                        "symbol": x["name"], "listed_ts": f[0]["time"] / 1000 if f else None})
        return out

    def _candles(self, sym, iv, a, b):
        d = get(self.U, post={"type": "candleSnapshot", "req": {"coin": sym, "interval": iv, "startTime": int(a * 1000), "endTime": int(b * 1000)}}, tag=self.name)
        if iv == "1h" and not d:  # only the latest ~5,000 candles are kept: 4h bars reach ~830 days back
            d = get(self.U, post={"type": "candleSnapshot", "req": {"coin": sym, "interval": "4h", "startTime": int((a - 4 * H) * 1000), "endTime": int(b * 1000)}}, tag=self.name)
        return [(int(x["t"]) // 1000, _f(x.get("c"))) for x in (d if isinstance(d, list) else []) if isinstance(x, dict)]


class OKXPerp(Venue):
    name, kind, test_symbol, precise = "okx_perp", "perp", "BTC-USDT-SWAP", True

    def markets(self):
        d = get("https://www.okx.com/api/v5/public/instruments", {"instType": "SWAP"}, tag=self.name) or {}
        return [{"base": (x.get("instFamily") or "-").split("-")[0], "quote": (x.get("instFamily") or "-").split("-")[1], "symbol": x.get("instId"),
                 "listed_ts": int(x.get("listTime") or 0) / 1000 or None} for x in d.get("data") or []]

    def candles(self, sym, iv, a, b):
        a, b, out, after = int(min(a, b)), int(max(a, b)), [], int(max(a, b)) * 1000
        for _ in range(30):
            d = get("https://www.okx.com/api/v5/market/history-candles", {"instId": sym, "bar": "1Dutc" if iv == "1d" else "1H", "after": after, "limit": 100}, tag=self.name) or {}
            rows = d.get("data") or []
            if not rows: break
            out += _rows(rows, 0, 4, ms=True)
            after = int(rows[-1][0])
            if after / 1000 <= a: break
            time.sleep(0.12)
        return sorted({x for x in out if a - 2 * H <= x[0] <= b + 2 * H})


class GatePerp(Venue):
    name, kind, test_symbol, precise = "gate_perp", "perp", "BTC_USDT", True
    span_d = {"1d": 1900, "1h": 1900 / 24}

    def markets(self):
        d = get("https://api.gateio.ws/api/v4/futures/usdt/contracts", tag=self.name) or []
        return [{"base": x["name"].split("_")[0], "quote": "USDT", "symbol": x["name"], "listed_ts": x.get("launch_time") or x.get("create_time")} for x in d if isinstance(x, dict)]

    def _candles(self, sym, iv, a, b):
        d = get("https://api.gateio.ws/api/v4/futures/usdt/candlesticks", {"contract": sym, "interval": iv, "from": int(a), "to": int(b)}, tag=self.name)
        if iv == "1h" and not d:  # 1h history only reaches ~10,000 points back: use 4h bars for older windows
            d = get("https://api.gateio.ws/api/v4/futures/usdt/candlesticks", {"contract": sym, "interval": "4h", "from": int(a) - 4 * H, "to": int(b)}, tag=self.name)
        return [(int(x["t"]), _f(x.get("c"))) for x in (d if isinstance(d, list) else []) if isinstance(x, dict)]


class MEXCPerp(Venue):
    name, kind, test_symbol, precise = "mexc_perp", "perp", "BTC_USDT", True
    span_d = {"1d": 1900, "1h": 1900 / 24}

    def markets(self):
        d = get("https://contract.mexc.com/api/v1/contract/detail", tag=self.name) or {}
        return [{"base": x["symbol"][:-5], "quote": "USDT", "symbol": x["symbol"], "listed_ts": (x.get("createTime") or 0) / 1000 or None}
                for x in d.get("data") or [] if x.get("symbol", "").endswith("_USDT")]

    def _candles(self, sym, iv, a, b):
        d = get(f"https://contract.mexc.com/api/v1/contract/kline/{sym}", {"interval": "Day1" if iv == "1d" else "Min60", "start": a, "end": b}, tag=self.name) or {}
        x = d.get("data") or {}
        return [(int(t), _f(c)) for t, c in zip(x.get("time") or [], x.get("close") or [])]


class KuCoinPerp(Venue):
    name, kind, test_symbol, precise = "kucoin_perp", "perp", "XBTUSDTM", True
    span_d = {"1d": 190, "1h": 190 / 24}

    def markets(self):
        d = get("https://api-futures.kucoin.com/api/v1/contracts/active", tag=self.name) or {}
        return [{"base": norm_base(x.get("baseCurrency")), "quote": x.get("quoteCurrency"), "symbol": x.get("symbol"),
                 "listed_ts": (x.get("firstOpenDate") or 0) / 1000 or None} for x in d.get("data") or [] if x.get("symbol", "").endswith("USDTM")]

    def _candles(self, sym, iv, a, b):
        d = get("https://api-futures.kucoin.com/api/v1/kline/query", {"symbol": sym, "granularity": 1440 if iv == "1d" else 60, "from": a * 1000, "to": b * 1000}, tag=self.name) or {}
        return _rows(d.get("data"), 0, 4, ms=True)


class KrakenFutures(Venue):
    name, kind, test_symbol, precise = "kraken_perp", "perp", "PF_XBTUSD", True
    span_d = {"1d": 1900, "1h": 1900 / 24}

    def markets(self):
        d = get("https://futures.kraken.com/derivatives/api/v3/instruments", tag=self.name) or {}
        out = []
        for x in d.get("instruments") or []:
            s = x.get("symbol", "")
            if not s.startswith("PF_") or not s.endswith("USD"): continue
            od = x.get("openingDate")
            out.append({"base": norm_base(s[3:-3]), "quote": "USD", "symbol": s, "listed_ts": _utc(od.replace("Z", "")) if od else None})
        return out

    def _candles(self, sym, iv, a, b):
        d = get(f"https://futures.kraken.com/api/charts/v1/trade/{sym}/{iv}", {"from": a, "to": b}, tag=self.name) or {}
        return [(int(x["time"]) // 1000, _f(x.get("close"))) for x in d.get("candles") or []]


ALL_VENUES = [Bithumb(), BybitSpot(), KuCoin(), MEXC(), Kraken(), Korbit(), Coinone(), HTX(), CryptoCom(), Bitvavo(), Bitstamp(),
              Bitfinex(), Poloniex(), BingX(), LBank(), WhiteBIT(), Phemex(), Toobit(), WazirX(), Indodax(), Bitkub(),
              BtcTurk(), CoinDCX(), XT(),
              BinancePerp(), BybitPerp(), HyperliquidPerp(), OKXPerp(), GatePerp(), MEXCPerp(), KuCoinPerp(), AsterPerp(), KrakenFutures()]
REGISTRY = {v.name: v for v in ALL_VENUES}
NOT_TRACKABLE = {
    "robinhood": "no public market-data API (trading API needs account keys; no listing history)",
    "bitflyer": "public API has no historical candles (recent executions only)",
    "coincheck": "public API has no historical candles",
    "binance_alpha": "no public historical list of Alpha tokens with times",
    "dydx": "perp markets publish no listing time; small next to the CEX perps",
    "bitmart": "api-cloud hosts don't resolve from Fly syd (DNS), both hosts tried 12-06",
}


def quote_ok(q: str) -> bool:
    return (q or "").upper() in QUOTES
