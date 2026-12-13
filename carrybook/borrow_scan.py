"""Multi-venue borrow scanner (12-12, Jerome: 'pull the data from all of the exchanges to figure out which of them
reliably has coins to borrow'). READ-ONLY: never places orders, never touches the carry book or the shortbook.

Two questions, logged every SCAN_POLL_S (300) to SCAN_DIR (/data/carry/bscan), appended line by line:
 1. Which venue has coins to LEND when we need them?  For every coin on the watch list (fixed history list + Bybit
    perps paying the long >= 1 %/d now + carry-book candidates + every coin in a spot-rich moment) it logs the
    lendable supply each venue shows and its borrow rate:
      binance  /sapi/v1/margin/available-inventory (MARGIN pool, signed READ-ONLY key in .bnkey) + next hourly rate
      bybit    /v5/spot-margin-trade/flexible-available-inventory (signed; key from env or .bykey) + VIP-1 table rate
      okx      /api/v5/finance/savings/lending-rate-summary (public; RATE ONLY: the 12-12 probe showed avgAmt empty for
               every currency incl. BTC, so OKX gives no amount; logged as qty 'rate', left out of the $ shares)
      bitfinex /v2/funding/stats/f{COIN}/hist (public; offered funding minus funding used = unused offers)
      gate     with a READ-ONLY key in .gatekey (12-12): signed GET /unified/batch_borrowable (account max borrowable,
               capped by the account's collateral, so it can understate supply) else /margin/uni/borrowable per
               USDT pair (classic account), + /unified/estimate_rate (hourly); the public /unified/currencies row is
               kept raw under 'extra' to see whether it carries a platform amount. Without the key: borrowable FLAG
               from /margin/uni/currency_pairs. GET only: no order, transfer or settings endpoint is ever called.
 2. Spot-rich moments (the basisrev trade: sell rich spot with borrowed coins, long the perp): bulk tickers of
    spot binance/bybit/okx/gate/bitget/kucoin/mexc and perps of the same seven; a moment = a spot BID >= SCAN_PREM
    (3) % above the cheapest perp ASK and <= 25 % (above that = same ticker, different coin), with >= 2 perp venues
    within 1 % of each other. Each moment row carries every venue's supply for that coin at that time.
Files: scan.jsonl (one 'borrow' row per coin per cycle, one 'prem' row per moment), scan.log. Atomic state file
state.json (Bitfinex coins with no funding market, re-checked every 6 h). A restart resumes by appending.
  python borrow_scan.py probe [COIN ...]   one cycle printed (no write) + raw sample of each venue's reply
  python borrow_scan.py run                loop
  python borrow_scan.py summary [--since-h H]   venues ranked by % of signals with >= $1k / $5k lendable;
                                                spot-rich episodes and how much of them was borrowable, where
  python borrow_scan.py stop               stops the loop (matches only 'borrow_scan.py run')"""
from __future__ import annotations
import hashlib, hmac, json, os, re, signal, sqlite3, statistics as st, sys, time, urllib.error, urllib.request
from urllib.parse import urlencode

E = os.environ
DIR = E.get("SCAN_DIR", "/data/carry/bscan")
KEYDIR = E.get("SCAN_KEYDIR", "/data/carry")
OUT = os.path.join(DIR, "scan.jsonl")
STATE = os.path.join(DIR, "state.json")
POLL_S = float(E.get("SCAN_POLL_S", 300))
PREM = float(E.get("SCAN_PREM", 3.0))
PREM_MAX = 25.0
FUND_PD = float(E.get("SCAN_FUND_PD", 1.0))
PAPER_DB = os.path.join(KEYDIR, "paper.db")
HISTORY = ["MEME", "VANA", "ZETA", "EUL", "BIGTIME", "THE", "MOVE", "BARD", "ZKC", "UMA", "ERA", "BERA", "ACE", "BLUR",
           "EVAA", "MMT", "STABLE", "HNT", "INIT", "BTW", "QNT", "ONDO"]
STABLE = {"USDT", "USDC", "FDUSD", "USD", "DAI", "TUSD", "USDE", "BUSD", "PYUSD", "USD1", "EUR", "TRY", "BRL"}
MULT_RE = re.compile(r"^(1000000|100000|10000|1000|100)([A-Z].*)$")
ALIAS = {"XBT": "BTC"}
LAST_ERR: dict[str, str] = {}


def get(url, params=None, headers=None, tag="?"):
    """json or None; the error text (never headers) goes to LAST_ERR[tag]."""
    if params: url += ("&" if "?" in url else "?") + urlencode(params)
    for a in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "carry-borrowscan", "Accept": "application/json",
                                                       **(headers or {})})
            with urllib.request.urlopen(req, timeout=15) as r:
                LAST_ERR.pop(tag, None)
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            try: body = e.read().decode()[:160]
            except Exception: body = ""
            LAST_ERR[tag] = f"HTTP {e.code} {body}"
            if e.code in (418, 429, 503): time.sleep(3 * (a + 1)); continue
            return None
        except Exception as e:  # noqa: BLE001
            LAST_ERR[tag] = type(e).__name__
            time.sleep(1)
    return None


def f(x):
    try: return float(x)
    except (TypeError, ValueError): return None


def norm(base):
    """'1000PEPE' -> ('PEPE', 1000.0)."""
    b = (base or "").upper().replace("-", "")
    m = MULT_RE.match(b)
    k = 1.0
    if m: k, b = float(m.group(1)), m.group(2)
    return ALIAS.get(b, b), k


def split_sym(sym, quotes=("USDT", "USDC", "FDUSD")):
    for q in quotes:
        if sym.endswith(q) and len(sym) > len(q): return sym[:-len(q)], q
    return None, None


# ------------------------------------------------------------ bulk quotes -> {venue: {base: (bid, ask)}} per coin
def _bn(host, path, tag):
    d = get(host + path, tag=tag) or []
    out = {}
    for x in d if isinstance(d, list) else []:
        b, q = split_sym(x.get("symbol", ""))
        if b: out[b] = (f(x.get("bidPrice")), f(x.get("askPrice")))
    return out


def _bybit(cat, tag):
    d = get("https://api.bybit.com/v5/market/tickers", {"category": cat}, tag=tag) or {}
    out = {}
    for x in (d.get("result") or {}).get("list") or []:
        b, q = split_sym(x.get("symbol", ""), ("USDT",) if cat == "linear" else ("USDT", "USDC"))
        if b: out[b] = (f(x.get("bid1Price")), f(x.get("ask1Price")))
    return out


def _okx(typ, tag):
    d = get("https://www.okx.com/api/v5/market/tickers", {"instType": typ}, tag=tag) or {}
    out = {}
    for x in d.get("data") or []:
        p = x.get("instId", "").split("-")
        if len(p) >= 2 and p[1] in ("USDT", "USDC") and (typ == "SPOT" or (len(p) == 3 and p[2] == "SWAP")):
            out[p[0]] = (f(x.get("bidPx")), f(x.get("askPx")))
    return out


def _gate(perp, tag):
    url = "https://api.gateio.ws/api/v4/futures/usdt/tickers" if perp else "https://api.gateio.ws/api/v4/spot/tickers"
    d = get(url, tag=tag) or []
    out = {}
    for x in d if isinstance(d, list) else []:
        s = x.get("contract" if perp else "currency_pair", "")
        if s.endswith("_USDT"): out[s[:-5]] = (f(x.get("highest_bid")), f(x.get("lowest_ask")))
    return out


def _bitget(perp, tag):
    if perp: d = get("https://api.bitget.com/api/v2/mix/market/tickers", {"productType": "USDT-FUTURES"}, tag=tag) or {}
    else: d = get("https://api.bitget.com/api/v2/spot/market/tickers", tag=tag) or {}
    out = {}
    for x in d.get("data") or []:
        b, q = split_sym(x.get("symbol", ""), ("USDT",))
        if b: out[b] = (f(x.get("bidPr")), f(x.get("askPr")))
    return out


def _kucoin(perp, tag):
    out = {}
    if perp:
        d = get("https://api-futures.kucoin.com/api/v1/allTickers", tag=tag) or {}
        for x in d.get("data") or []:
            s = x.get("symbol", "")
            if s.endswith("USDTM"): out[s[:-5]] = (f(x.get("bestBidPrice")), f(x.get("bestAskPrice")))
    else:
        d = get("https://api.kucoin.com/api/v1/market/allTickers", tag=tag) or {}
        for x in (d.get("data") or {}).get("ticker") or []:
            s = x.get("symbol", "")
            if s.endswith("-USDT"): out[s[:-5]] = (f(x.get("buy")), f(x.get("sell")))
    return out


def _mexc_perp(tag):
    d = get("https://contract.mexc.com/api/v1/contract/ticker", tag=tag) or {}
    out = {}
    for x in d.get("data") or []:
        s = x.get("symbol", "") if isinstance(x, dict) else ""
        if s.endswith("_USDT"): out[s[:-5]] = (f(x.get("bid1")), f(x.get("ask1")))
    return out


SPOT = {"binance": lambda: _bn("https://api.binance.com", "/api/v3/ticker/bookTicker", "q_binance_spot"),
        "bybit": lambda: _bybit("spot", "q_bybit_spot"), "okx": lambda: _okx("SPOT", "q_okx_spot"),
        "gate": lambda: _gate(False, "q_gate_spot"), "bitget": lambda: _bitget(False, "q_bitget_spot"),
        "kucoin": lambda: _kucoin(False, "q_kucoin_spot"),
        "mexc": lambda: _bn("https://api.mexc.com", "/api/v3/ticker/bookTicker", "q_mexc_spot")}
PERP = {"binance": lambda: _bn("https://fapi.binance.com", "/fapi/v1/ticker/bookTicker", "q_binance_perp"),
        "bybit": lambda: _bybit("linear", "q_bybit_perp"), "okx": lambda: _okx("SWAP", "q_okx_perp"),
        "gate": lambda: _gate(True, "q_gate_perp"), "bitget": lambda: _bitget(True, "q_bitget_perp"),
        "kucoin": lambda: _kucoin(True, "q_kucoin_perp"), "mexc": lambda: _mexc_perp("q_mexc_perp")}


def quotes(table):
    """{venue: {coin: (bid, ask)}} with 1000X prices divided back to one coin; a failed venue is {}."""
    out = {}
    for v, fn in table.items():
        try: raw = fn() or {}
        except Exception as e:  # noqa: BLE001
            LAST_ERR[f"q_{v}"] = type(e).__name__; raw = {}
        m = {}
        for b, (bid, ask) in raw.items():
            c, k = norm(b)
            if not c or c in STABLE or not bid or not ask or bid <= 0 or ask <= 0: continue
            if c in m and m[c][2] == 1.0 and k != 1.0: continue   # keep the plain symbol over a 1000X one
            m[c] = (bid / k, ask / k, k)
        out[v] = {c: (b, a) for c, (b, a, _) in m.items()}
    return out


def premiums(spot, perp, lo=PREM, hi=PREM_MAX):
    """Spot-rich moments: [{coin, spot_venue, prem_pct, spot_bid, perp_venue, perp_ask, n_perps}]."""
    rows = []
    coins = {c for d in spot.values() for c in d}
    for c in coins:
        asks = sorted((d[c][1], v) for v, d in perp.items() if c in d)
        if len(asks) < 2: continue
        if asks[1][0] / asks[0][0] - 1 > 0.01: continue        # cheapest two perps must agree within 1 %
        pa, pv = asks[0]
        for sv, d in spot.items():
            if c not in d: continue
            p = (d[c][0] / pa - 1) * 100
            if lo <= p <= hi:
                rows.append(dict(coin=c, spot_venue=sv, prem_pct=round(p, 3), spot_bid=d[c][0], perp_venue=pv,
                                 perp_ask=pa, n_perps=len(asks)))
    return rows


def mid_usd(spot, c):
    xs = [(b + a) / 2 for d in spot.values() for k, (b, a) in d.items() if k == c]
    return st.median(xs) if xs else None


# ------------------------------------------------------------ lendable supply per venue
def _keyfile(name):
    try:
        k, s = [x.strip() for x in open(os.path.join(KEYDIR, name)).read().split("\n")[:2]]
        return (k, s) if k and s else None
    except Exception:
        return None


class Binance:
    def __init__(self):
        self.keys = _keyfile(".bnkey")

    def signed(self, path, params, tag):
        if not self.keys: return None
        k, s = self.keys
        qs = urlencode(dict(params, timestamp=int(time.time() * 1000), recvWindow=10000))
        qs += "&signature=" + hmac.new(s.encode(), qs.encode(), hashlib.sha256).hexdigest()
        return get(f"https://api.binance.com{path}?{qs}", headers={"X-MBX-APIKEY": k}, tag=tag)

    def supply(self, coins):
        """{coin: (qty or None, rate %/d or None)}"""
        inv = (self.signed("/sapi/v1/margin/available-inventory", {"type": "MARGIN"}, "b_binance") or {}).get("assets") or {}
        rate = {}
        cs = sorted(coins)
        for i in range(0, len(cs), 20):
            for x in self.signed("/sapi/v1/margin/next-hourly-interest-rate",
                                 {"assets": ",".join(cs[i:i + 20]), "isIsolated": "FALSE"}, "b_binance_rate") or []:
                r = f(x.get("nextHourlyInterestRate"))
                if r is not None: rate[x.get("asset")] = r * 2400
        if not inv and "b_binance" in LAST_ERR: return {}
        return {c: ((f(inv.get(c)) if c in inv else 0.0) if inv else None, rate.get(c)) for c in coins}


class Bybit:
    def __init__(self):
        k, s = E.get("BYBIT_API_KEY", ""), E.get("BYBIT_API_SECRET", "")
        self.keys = (k, s) if k and s else _keyfile(".bykey")

    def signed(self, path, params, tag):
        if not self.keys: return None
        k, s = self.keys
        qs, ts, rw = urlencode(params), str(int(time.time() * 1000)), "10000"
        sig = hmac.new(s.encode(), (ts + k + rw + qs).encode(), hashlib.sha256).hexdigest()
        d = get(f"https://api.bybit.com{path}?{qs}", headers={"X-BAPI-API-KEY": k, "X-BAPI-TIMESTAMP": ts,
                                                             "X-BAPI-RECV-WINDOW": rw, "X-BAPI-SIGN": sig}, tag=tag)
        if d is None: return None
        if d.get("retCode") != 0:
            LAST_ERR[tag] = f"ret {d.get('retCode')} {str(d.get('retMsg'))[:80]}"; return None
        return d.get("result") or {}

    def supply(self, coins):
        d = get("https://api.bybit.com/v5/spot-margin-trade/data", tag="b_bybit_vip") or {}
        vip = {}
        for lvl in (d.get("result") or {}).get("vipCoinList") or []:
            name = "".join(ch for ch in str(lvl.get("vipLevel")).lower() if ch.isalnum())
            if name in ("vip1", "novip"):
                for c in lvl.get("list") or []:
                    if c.get("borrowable") and (name == "vip1" or c["currency"] not in vip):
                        vip[c["currency"]] = f(c.get("hourlyBorrowRate"))
        out = {}
        for c in coins:
            if c not in vip:
                out[c] = (0.0, None); continue                   # not borrowable on Bybit at all
            r = self.signed("/v5/spot-margin-trade/flexible-available-inventory", {"currency": c}, "b_bybit")
            out[c] = (f((r or {}).get("availableInventory")) if r is not None else None,
                      None if vip[c] is None else vip[c] * 2400)
            time.sleep(0.15)
        return out


class Okx:
    keys = True

    def supply(self, coins):
        d = get("https://www.okx.com/api/v5/finance/savings/lending-rate-summary", tag="b_okx") or {}
        rows = {x.get("ccy"): x for x in d.get("data") or [] if isinstance(x, dict)}
        if not rows: return {}
        out = {}
        for c in coins:
            x = rows.get(c)
            if not x: continue                     # absent = unknown, never 0
            amt = f(x.get("avgAmt"))               # empty on every row seen (12-12 probe)
            est = f(x.get("estRate")) or f(x.get("avgRate"))
            out[c] = ("rate" if amt is None else amt,
                      None if est is None else est * 100 / 365)   # annual fraction (0.005 = 0.5 %/yr), unconfirmed
        return out


class Bitfinex:
    keys = True

    def __init__(self, state):
        self.state = state                                    # {"bfx_none": {coin: ts}}

    def supply(self, coins):
        none = self.state.setdefault("bfx_none", {})
        out = {}
        for c in coins:
            if time.time() - none.get(c, 0) < 6 * 3600:
                out[c] = (0.0, None); continue
            d = get(f"https://api-pub.bitfinex.com/v2/funding/stats/f{c}/hist", {"limit": 1}, tag="b_bitfinex")
            time.sleep(1.0)
            if not isinstance(d, list) or not d or not isinstance(d[0], list) or len(d[0]) < 9:
                if isinstance(d, list) or "HTTP 4" in LAST_ERR.get("b_bitfinex", "") or "HTTP 500" in LAST_ERR.get("b_bitfinex", ""):
                    none[c] = time.time(); out[c] = (0.0, None)   # no funding market for this coin
                continue
            r = d[0]
            amt, used, frr = f(r[7]), f(r[8]), f(r[3])
            out[c] = (None if amt is None else max(0.0, amt - (used or 0)), None if frr is None else frr * 365 * 100)
        return out


class GateKey:
    """Gate v4 READ-ONLY reads with the key in KEYDIR/.gatekey (line 1 key, line 2 secret). GET only."""
    H, P = "https://api.gateio.ws", "/api/v4"
    GET_ONLY = ("/unified/batch_borrowable", "/unified/estimate_rate", "/margin/uni/borrowable", "/unified/accounts")

    def __init__(self):
        self.keys = _keyfile(".gatekey")
        self.mode = None   # 'unified' | 'classic' after the first read

    def signed(self, path, params, tag):
        assert path in self.GET_ONLY, path
        if not self.keys: return None
        k, s = self.keys
        q = urlencode(params, safe=",")   # raw commas: sign exactly what Gate sees (12-12 401 on currencies=A%2CB)
        ts = str(int(time.time()))
        msg = "\n".join(["GET", self.P + path, q, hashlib.sha512(b"").hexdigest(), ts])
        sign = hmac.new(s.encode(), msg.encode(), hashlib.sha512).hexdigest()
        return get(self.H + self.P + path + (f"?{q}" if q else ""), headers={"KEY": k, "Timestamp": ts, "SIGN": sign},
                   tag=tag)

    def supply(self, coins):
        cs = sorted(coins)
        pub = get(self.H + self.P + "/unified/currencies", tag="b_gate_cur") or []
        cur = {x.get("name"): x for x in pub if isinstance(x, dict)}
        pairs = get(self.H + self.P + "/margin/uni/currency_pairs", tag="b_gate") or []
        ok = {str(x.get("currency_pair", "")).split("_")[0] for x in pairs if isinstance(x, dict)
              and str(x.get("currency_pair", "")).endswith("_USDT")}
        amt, rate = {}, {}
        if self.mode in (None, "unified"):
            for i in range(0, len(cs), 10):
                d = self.signed("/unified/batch_borrowable", {"currencies": ",".join(cs[i:i + 10])}, "b_gate_bb")
                if not isinstance(d, list):
                    if self.mode is None: self.mode = "classic"
                    break
                self.mode = "unified"
                for x in d:
                    if isinstance(x, dict): amt[x.get("currency")] = f(x.get("amount"))
            for i in range(0, len(cs), 10):
                d = self.signed("/unified/estimate_rate", {"currencies": ",".join(cs[i:i + 10])}, "b_gate_rate")
                for c, r in (d or {}).items() if isinstance(d, dict) else ():
                    if f(r) is not None: rate[c] = f(r) * 2400
        if self.mode == "classic":
            for c in cs:
                if c not in ok: continue
                d = self.signed("/margin/uni/borrowable", {"currency": c, "currency_pair": f"{c}_USDT"}, "b_gate_ub")
                if isinstance(d, dict): amt[c] = f(d.get("borrowable"))
                time.sleep(0.1)
        if not amt and not ok: return {}
        out = {}
        for c in cs:
            ex = {k: v for k, v in (cur.get(c) or {}).items() if k != "name"} or None
            if c in amt and amt[c] is not None: out[c] = (amt[c], rate.get(c), ex)
            elif c in ok: out[c] = ("flag", rate.get(c), ex)
            elif ok: out[c] = (0.0, None, ex)
        return out


class GateFlag:
    keys = True

    def supply(self, coins):
        d = get("https://api.gateio.ws/api/v4/margin/uni/currency_pairs", tag="b_gate") or []
        ok = {str(x.get("currency_pair", "")).split("_")[0] for x in d if isinstance(x, dict)
              and str(x.get("currency_pair", "")).endswith("_USDT")}
        if not ok: return {}
        return {c: ("flag" if c in ok else 0.0, None) for c in coins}


# ------------------------------------------------------------ watch list
def funding_coins(pd_min=FUND_PD):
    """Bybit perps whose live funding pays the long >= pd_min %/d."""
    iv, cur = {}, ""
    for _ in range(5):
        d = get("https://api.bybit.com/v5/market/instruments-info", {"category": "linear", "limit": 1000,
                                                                   **({"cursor": cur} if cur else {})}, tag="w_inst") or {}
        res = d.get("result") or {}
        for x in res.get("list") or []: iv[x.get("symbol")] = f(x.get("fundingInterval")) or 480
        cur = res.get("nextPageCursor") or ""
        if not cur: break
    d = get("https://api.bybit.com/v5/market/tickers", {"category": "linear"}, tag="w_tick") or {}
    out = set()
    for x in (d.get("result") or {}).get("list") or []:
        r = f(x.get("fundingRate"))
        b, q = split_sym(x.get("symbol", ""), ("USDT",))
        if r is None or not b: continue
        if -r * 100 * 1440 / (iv.get(x["symbol"]) or 480) >= pd_min: out.add(norm(b)[0])
    return out


def book_coins(now):
    out = set()
    try:
        db = sqlite3.connect(f"file:{PAPER_DB}?mode=ro", uri=True)
        for (p,) in db.execute("SELECT perp FROM positions WHERE status='open'"): out.add(norm(p.replace("USDT", ""))[0])
        for (d,) in db.execute("SELECT data FROM events WHERE ts >= ? AND kind IN ('open','pass')", (now - 900,)):
            p = json.loads(d).get("perp")
            if p: out.add(norm(p.replace("USDT", ""))[0])
        db.close()
    except Exception:  # noqa: BLE001
        pass
    return out


# ------------------------------------------------------------ one cycle
def cycle(state, venues=None, extra=()):
    now = time.time()
    spot, perp = quotes(SPOT), quotes(PERP)
    prem = premiums(spot, perp)
    fund = funding_coins()
    book = book_coins(now)
    watch = set(HISTORY) | fund | book | {p["coin"] for p in prem} | set(extra)
    gk = GateKey() if venues is None else None
    venues = venues or {"binance": Binance(), "bybit": Bybit(), "okx": Okx(), "bitfinex": Bitfinex(state),
                        "gate": gk if gk.keys else GateFlag()}
    sup = {}
    for v, obj in venues.items():
        if not getattr(obj, "keys", True): continue
        try: sup[v] = obj.supply(sorted(watch)) or {}
        except Exception as e:  # noqa: BLE001
            LAST_ERR[f"b_{v}"] = f"{type(e).__name__}: {e}"[:120]; sup[v] = {}
    rows = []
    for c in sorted(watch):
        px = mid_usd(spot, c)
        why = [w for w, s in (("history", set(HISTORY)), ("funding", fund), ("book", book),
                              ("prem", {p["coin"] for p in prem})) if c in s]
        lend = {}
        for v, d in sup.items():
            if c not in d or d[c][0] is None: lend[v] = None; continue
            q, r = d[c][0], d[c][1]
            usd = None if q is None or isinstance(q, str) or px is None else round(q * px)
            lend[v] = dict(qty=q, usd=usd, rate_pd=None if r is None else round(r, 4))
            if len(d[c]) > 2 and d[c][2]: lend[v]["extra"] = d[c][2]
        rows.append(dict(t="borrow", ts=round(now), coin=c, px=px, why=why, spot=sorted(v for v in spot if c in spot[v]),
                         lend=lend))
    by_coin = {r["coin"]: r["lend"] for r in rows}
    for p in prem:
        rows.append(dict(t="prem", ts=round(now), **p, lend=by_coin.get(p["coin"], {})))
    errs = {k: v for k, v in LAST_ERR.items()}
    return rows, dict(spot={v: len(d) for v, d in spot.items()}, perp={v: len(d) for v, d in perp.items()},
                      watch=len(watch), prem=len(prem), errs=errs)


def _save_state(state):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as fh: json.dump(state, fh)
    os.replace(tmp, STATE)


def _load_state():
    try: return json.load(open(STATE))
    except Exception: return {}


def _alarm(*_): raise TimeoutError("cycle over 280 s")


def run():
    os.makedirs(DIR, exist_ok=True)
    signal.signal(signal.SIGALRM, _alarm)
    state = _load_state()
    print(time.strftime("%m-%d %H:%M:%S"), "start", json.dumps(dict(poll=POLL_S, prem=PREM, binance_key=bool(Binance().keys),
                                                                    bybit_key=bool(Bybit().keys))), flush=True)
    while True:
        t = time.time()
        signal.alarm(280)
        try:
            rows, info = cycle(state)
            with open(OUT, "a") as fh:
                for r in rows: fh.write(json.dumps(r) + "\n")
                fh.flush(); os.fsync(fh.fileno())
            _save_state(state)
            print(time.strftime("%m-%d %H:%M:%S"), "logged", info["watch"], "coins,", info["prem"], "spot-rich |",
                  "spot", info["spot"], "perp", info["perp"], "| errs", json.dumps(info["errs"])[:300], flush=True)
        except Exception as e:  # noqa: BLE001
            print(time.strftime("%m-%d %H:%M:%S"), "error", f"{type(e).__name__}: {e}"[:200], flush=True)
        finally:
            signal.alarm(0)
        time.sleep(max(5.0, POLL_S - (time.time() - t)))


# ------------------------------------------------------------ summary
VENUES = ("binance", "bybit", "okx", "bitfinex", "gate")


def summary(path=OUT, since_h=None, out=print):
    t_min = time.time() - since_h * 3600 if since_h else 0
    B, P = [], []
    for line in open(path):
        try: r = json.loads(line)
        except Exception: continue
        if r["ts"] < t_min: continue
        (B if r["t"] == "borrow" else P).append(r)
    if not B: out("no rows yet"); return
    t0, t1 = min(r["ts"] for r in B), max(r["ts"] for r in B)
    days = max((t1 - t0) / 86400, 1 / 288)
    out(f"borrow scan {time.strftime('%m-%d %H:%M', time.gmtime(t0))} -> {time.strftime('%m-%d %H:%M', time.gmtime(t1))} UTC"
        f" ({days:.2f} d), {len(B)} coin-checks, {len(P)} spot-rich rows")

    def rank(rows, title):
        out(f"\n{title}: share of signals where the venue shows lendable supply (no reply = left out)")
        out(f"{'venue':9} {'n':>6} {'>=$1k':>7} {'>=$5k':>7} {'median $':>10} {'rate %/d':>9}  note")
        for v in VENUES:
            xs = [r["lend"].get(v) for r in rows if r["lend"].get(v) is not None]
            if not xs: out(f"{v:9} {0:>6}  (no data)"); continue
            if v == "gate" and all(isinstance(x["qty"], str) for x in xs):
                fl = sum(1 for x in xs if x["qty"] == "flag")
                out(f"{v:9} {len(xs):>6} {'':>7} {'':>7} {'':>10} {'':>9}  borrowable flag on {fl / len(xs):.0%} (amount needs a key)")
                continue
            if v == "okx" and all(x["qty"] == "rate" for x in xs):
                rr = [x["rate_pd"] for x in xs if x["rate_pd"] is not None]
                out(f"{v:9} {len(xs):>6} {'':>7} {'':>7} {'':>10} {'-' if not rr else f'{st.median(rr):.4f}':>9}  rate only, OKX publishes no amount")
                continue
            us = [x["usd"] or 0 for x in xs]
            rates = [x["rate_pd"] for x in xs if x["rate_pd"] is not None and (x["usd"] or 0) > 0]
            note = {"okx": "24 h avg lent (supply proxy)", "bitfinex": "unused funding offers",
                    "binance": "platform margin pool", "bybit": "available inventory",
                    "gate": "account max borrowable (collateral-capped)"}[v]
            out(f"{v:9} {len(xs):>6} {sum(u >= 1000 for u in us) / len(us):>7.0%} {sum(u >= 5000 for u in us) / len(us):>7.0%}"
                f" {st.median(us):>10,.0f} {'-' if not rates else f'{st.median(rates):.3f}':>9}  {note}")
        anyv = [max([(r['lend'].get(v) or {}).get('usd') or 0 for v in VENUES]) for r in rows]
        if anyv:
            out(f"{'ANY':9} {len(anyv):>6} {sum(u >= 1000 for u in anyv) / len(anyv):>7.0%} {sum(u >= 5000 for u in anyv) / len(anyv):>7.0%}"
                f" {st.median(anyv):>10,.0f}")
    rank(B, "ALL watched coins")
    rank([r for r in B if "funding" in r["why"] or "book" in r["why"]], "CARRY signals (funding >= 1%/d or book coin)")
    if not P:
        out("\nno spot-rich moments yet"); return
    # episodes: same coin + spot venue, gaps <= 2 polls
    P.sort(key=lambda r: (r["coin"], r["spot_venue"], r["ts"]))
    eps, cur = [], None
    for r in P:
        if cur and cur[0]["coin"] == r["coin"] and cur[0]["spot_venue"] == r["spot_venue"] and r["ts"] - cur[-1]["ts"] <= 2.5 * POLL_S:
            cur.append(r)
        else:
            cur = [r]; eps.append(cur)
    out(f"\nSPOT-RICH episodes (spot bid >= {PREM:g}% over the cheapest perp ask): {len(eps)} on "
        f"{len({e[0]['coin'] for e in eps})} coins, {len(eps) / days:.1f}/day")
    out(f"{'coin':9} {'spot':8} {'start UTC':11} {'min':>5} {'prem%':>6} {'max%':>6} | own-venue lend $ | best other venue $")
    cap_rows = []
    for e in sorted(eps, key=lambda e: e[0]["ts"]):
        s = e[0]; sv = s["spot_venue"]
        own = (s["lend"].get(sv) or {}).get("usd") if sv in VENUES else None
        oth = max([((s["lend"].get(v) or {}).get("usd") or 0, v) for v in VENUES if v != sv], default=(0, "-"))
        dur = (e[-1]["ts"] - s["ts"]) / 60 + POLL_S / 60
        cap_rows.append((s, own, dur))
        out(f"{s['coin']:9} {sv:8} {time.strftime('%m-%d %H:%M', time.gmtime(s['ts'])):11} {dur:>5.0f} {s['prem_pct']:>6.2f}"
            f" {max(r['prem_pct'] for r in e):>6.2f} | {'n/a' if own is None else f'{own:,.0f}':>16} | {oth[0]:>10,.0f} {oth[1]}")
    out("\nshare of episodes with lendable supply ON THE RICH SPOT VENUE at the start:")
    for lo in (1000, 5000):
        n = [o for _, o, _ in cap_rows if o is not None]
        out(f"  >= ${lo:,}: {sum(o >= lo for o in n)}/{len(n)} (venues without supply data: {len(cap_rows) - len(n)})")
    out("rough $/day if each episode reverted fully: (entry prem - 0.5% cost) x min(own-venue lend $, $10k) / days")
    tot = sum(max(0.0, s["prem_pct"] - 0.5) / 100 * min(o or 0, 10000) for s, o, _ in cap_rows)
    allp = sum(max(0.0, s["prem_pct"] - 0.5) / 100 * 10000 for s, o, _ in cap_rows)
    out(f"  borrowable: ${tot / days:,.0f}/day   vs   if borrow were unlimited at $10k: ${allp / days:,.0f}/day")
    by = {}
    for s, o, _ in cap_rows: by.setdefault(s["spot_venue"], []).append(o)
    out("  episodes by rich venue: " + ", ".join(f"{v} {len(x)}" for v, x in sorted(by.items(), key=lambda kv: -len(kv[1]))))


def stop():
    n = 0
    for p in os.listdir("/proc"):
        if not p.isdigit() or int(p) == os.getpid(): continue
        try: c = open(f"/proc/{p}/cmdline").read()
        except Exception: continue
        if "borrow_scan.py\x00run" in c:
            os.kill(int(p), signal.SIGTERM); n += 1
    print(f"stopped {n}")


def probe(coins):
    state = {}
    rows, info = cycle(state, extra=coins)
    g = GateKey()
    print("keys: binance", "yes" if Binance().keys else "NO", "| bybit", "yes" if Bybit().keys else "NO",
          "| gate", "yes" if g.keys else "NO")
    if g.keys:
        t = sorted(set(coins) or {"BTC", "ETH", "MEME"})[:10]
        print("raw gate batch_borrowable:", json.dumps(g.signed("/unified/batch_borrowable", {"currencies": ",".join(t)}, "raw_gbb"))[:300],
              LAST_ERR.get("raw_gbb", ""))
        print("raw gate uni borrowable BTC_USDT:", json.dumps(g.signed("/margin/uni/borrowable", {"currency": "BTC", "currency_pair": "BTC_USDT"}, "raw_gub"))[:300],
              LAST_ERR.get("raw_gub", ""))
        print("raw gate estimate_rate:", json.dumps(g.signed("/unified/estimate_rate", {"currencies": ",".join(t)}, "raw_gr"))[:300])
        cur = get("https://api.gateio.ws/api/v4/unified/currencies", tag="raw_gc") or []
        print("raw gate unified/currencies:", json.dumps([x for x in cur if isinstance(x, dict) and x.get("name") in t][:3])[:500])
    print("quotes per venue: spot", json.dumps(info["spot"]), "perp", json.dumps(info["perp"]))
    print("watch", info["watch"], "coins; spot-rich now", info["prem"])
    print("errors:", json.dumps(info["errs"]))
    d = get("https://www.okx.com/api/v5/finance/savings/lending-rate-summary", tag="raw_okx") or {}
    print("raw okx row:", json.dumps((d.get("data") or [None])[0])[:300])
    print("raw bitfinex fUSD:", json.dumps(get("https://api-pub.bitfinex.com/v2/funding/stats/fUSD/hist", {"limit": 1}, tag="raw_bfx"))[:300])
    show = set(coins) or {"MEME", "VANA", "ZETA"}
    for r in rows:
        if r["t"] == "prem" or r["coin"] in show: print(json.dumps(r))


def main(argv=None):
    a = argv if argv is not None else sys.argv[1:]
    cmd = a[0] if a else "summary"
    if cmd == "probe": probe([c.upper() for c in a[1:]])
    elif cmd == "run": run()
    elif cmd == "summary":
        h = float(a[a.index("--since-h") + 1]) if "--since-h" in a else None
        summary(since_h=h)
    elif cmd == "stop": stop()
    else: print(__doc__)


if __name__ == "__main__":
    main()
