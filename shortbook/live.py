"""Live mirror of the paper short book on Bybit (Gate as fallback). REAL MONEY when armed.

The paper book decides every trade; this module copies its new shorts to an exchange at a small size and covers
them when the paper position closes (7 days). It never decides anything the paper book didn't.

Modes (config `live`):
  0  off (default)
  1  armed. Without SB_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK it runs DRY: it logs and journals what it would
     trade (status 'dry', no keys needed, no orders). With the confirm string it places real orders.

Venue: Bybit linear when the paper book saw a Bybit perp for the token, else Gate USDT futures, else skip.
Size: min(live_trade_pct of live NAV, live_max_trade_usd, room under live_gross_cap_pct). Live NAV = exchange
equity (Bybit unified totalEquity + Gate futures total), so funding and fees are included.
Guards: only paper shorts opened after arming and at most live_max_lag_s old are copied; one live short per paper
short (paper_id UNIQUE, a row is written before the order is sent and reconciled by client order id after a
crash); 1x isolated only (Bybit unified accounts must be in ISOLATED_MARGIN, see `live-setup`); no new shorts
while NAV < live_min_nav_usd or after `live-stop` (state live_halt); covers are reduce-only market orders.
Keys come from env only: BYBIT_API_KEY / BYBIT_API_SECRET, GATE_API_KEY / GATE_API_SECRET. Create them with
withdrawals disabled and an IP allow-list."""
from __future__ import annotations
import hashlib, hmac, json, logging, math, os, time
from urllib.parse import urlencode
import httpx

log = logging.getLogger("shortbook.live")
LIVE_CONFIRM = "I_ACCEPT_TOTAL_LOSS_RISK"

SCHEMA = """
CREATE TABLE IF NOT EXISTS live_positions (
  id INTEGER PRIMARY KEY, paper_id INTEGER UNIQUE, base TEXT, venue TEXT, symbol TEXT, status TEXT,
  usd REAL, qty REAL, units REAL, entry_px REAL, entry_fee REAL, entry_ts REAL, due_ts REAL,
  exit_px REAL, exit_fee REAL, exit_ts REAL, pnl_usd REAL, link_open TEXT, link_close TEXT, note TEXT);
"""


class LiveError(Exception):
    pass


def _f(x, d=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def floor_step(x: float, step: float) -> float:
    if step <= 0:
        return x
    n = math.floor(x / step + 1e-9)
    return round(n * step, 12)


FREE_USE = 0.97   # share of a venue's free margin a new 1x short may use (fees, price moves)
COPYABLE = ("both", "utaOnly")   # instruments-info copyTrading values a UTA master's trade is copied on


def bybit_copy_flag(symbol: str, client=None) -> str | None:
    """Public read of Bybit's copyTrading flag for a linear symbol (none / both / utaOnly / normalOnly); None if unknown."""
    c = client or httpx.Client(timeout=10)
    try:
        r = c.get("https://api.bybit.com/v5/market/instruments-info", params={"category": "linear", "symbol": symbol})
        lst = ((r.json().get("result") or {}).get("list")) or []
        return lst[0].get("copyTrading") if lst else None
    except Exception:
        return None


# ---------------------------------------------------------------- Bybit v5
class BybitLive:
    name = "bybit"
    B = "https://api.bybit.com"
    RECV = "5000"

    def __init__(self, key: str, secret: str, client=None, now=time.time, sleep=time.sleep):
        self.key, self.secret = key, secret
        self.c = client or httpx.Client(timeout=10)
        self.now, self.sleep = now, sleep
        self.pos_idx = 0   # 0 = one-way; 2 = hedge-mode short side (copy-trading master accounts may be in hedge mode)

    def _req(self, method: str, path: str, params: dict | None = None, ok=(0,)) -> dict:
        ts = str(int(self.now() * 1000))
        if method == "GET":
            qs = urlencode(params or {})
            payload, url, body = qs, f"{self.B}{path}" + (f"?{qs}" if qs else ""), None
        else:
            body = json.dumps(params or {}, separators=(",", ":"))
            payload, url = body, f"{self.B}{path}"
        sign = hmac.new(self.secret.encode(), (ts + self.key + self.RECV + payload).encode(), hashlib.sha256).hexdigest()
        h = {"X-BAPI-API-KEY": self.key, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": self.RECV, "X-BAPI-SIGN": sign,
             "Content-Type": "application/json"}
        r = self.c.request(method, url, headers=h, content=body)
        try:
            d = r.json()
        except Exception:
            raise LiveError(f"bybit {path}: HTTP {r.status_code} {r.text[:200]}")
        if d.get("retCode") not in ok:
            raise LiveError(f"bybit {path}: {d.get('retCode')} {d.get('retMsg')}")
        return d.get("result") or {}

    def _order(self, params: dict) -> None:
        """Place an order with the account's position index; on Bybit's 'position idx not match position mode'
        (10001) switch one-way <-> hedge short side once and resend with the same client id."""
        try:
            self._req("POST", "/v5/order/create", {**params, "positionIdx": self.pos_idx})
        except LiveError as e:
            if "position idx" not in str(e).lower() and "positionidx" not in str(e).lower():
                raise
            self.pos_idx = 2 if self.pos_idx == 0 else 0
            self._req("POST", "/v5/order/create", {**params, "positionIdx": self.pos_idx})

    def copy_flag(self, symbol: str) -> str | None:
        d = self._req("GET", "/v5/market/instruments-info", {"category": "linear", "symbol": symbol})
        lst = d.get("list") or []
        return lst[0].get("copyTrading") if lst else None

    # reads
    def equity(self) -> float:
        d = self._req("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        return _f((d.get("list") or [{}])[0].get("totalEquity"))

    def available(self) -> float:
        """USD free for new margin. totalAvailableBalance is only filled in cross / portfolio margin: in
        ISOLATED_MARGIN (this account) Bybit returns it as an empty string, which read as $0 and skipped DIA on
        12-23. Then: USDT coin row walletBalance - totalPositionIM - totalOrderIM (same as drifttrader 12-10)."""
        a = self.wallet_raw()
        if str(a.get("totalAvailableBalance") or "").strip():
            return _f(a.get("totalAvailableBalance"))
        for c in a.get("coin") or []:
            if c.get("coin") == "USDT":
                return _f(c.get("walletBalance")) - _f(c.get("totalPositionIM")) - _f(c.get("totalOrderIM"))
        raise LiveError("bybit available: totalAvailableBalance empty and no USDT coin row")

    def wallet_raw(self) -> dict:
        d = self._req("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        return (d.get("list") or [{}])[0]

    def account(self) -> dict:
        return self._req("GET", "/v5/account/info")

    def last_price(self, symbol: str) -> float:
        d = self._req("GET", "/v5/market/tickers", {"category": "linear", "symbol": symbol})
        return _f((d.get("list") or [{}])[0].get("lastPrice"))

    def lot(self, symbol: str) -> tuple[float, float, float]:
        d = self._req("GET", "/v5/market/instruments-info", {"category": "linear", "symbol": symbol})
        f = ((d.get("list") or [{}])[0].get("lotSizeFilter")) or {}
        return _f(f.get("qtyStep")), _f(f.get("minOrderQty")), _f(f.get("minNotionalValue"), 5.0)

    def short_qty(self, symbol: str) -> float:
        d = self._req("GET", "/v5/position/list", {"category": "linear", "symbol": symbol})
        return sum(_f(p.get("size")) for p in d.get("list") or [] if p.get("side") == "Sell")

    def order(self, link: str) -> dict | None:
        for path in ("/v5/order/realtime", "/v5/order/history"):
            d = self._req("GET", path, {"category": "linear", "orderLinkId": link})
            if d.get("list"):
                o = d["list"][0]
                return {"status": o.get("orderStatus"), "qty": _f(o.get("cumExecQty")), "px": _f(o.get("avgPrice")),
                        "fee": _f(o.get("cumExecFee")), "id": o.get("orderId")}
        return None

    def find(self, symbol: str, link: str) -> dict | None:
        o = self.order(link)
        if o:
            o["units"] = o["qty"]
        return o

    # setup
    def setup(self, symbol: str) -> None:
        """1x isolated on this symbol. Unified accounts: margin mode is account-wide and must already be
        ISOLATED_MARGIN (python -m shortbook live-setup); classic accounts switch per symbol."""
        acct = self.account()
        if int(_f(acct.get("unifiedMarginStatus"), 1)) <= 1:
            self._req("POST", "/v5/position/switch-isolated", {"category": "linear", "symbol": symbol, "tradeMode": 1,
                                                               "buyLeverage": "1", "sellLeverage": "1"}, ok=(0, 110026))
        elif acct.get("marginMode") != "ISOLATED_MARGIN":
            raise LiveError(f"bybit margin mode is {acct.get('marginMode')}, not ISOLATED_MARGIN: run live-setup")
        self._req("POST", "/v5/position/set-leverage", {"category": "linear", "symbol": symbol, "buyLeverage": "1",
                                                        "sellLeverage": "1"}, ok=(0, 110043))

    def set_isolated(self) -> dict:
        return self._req("POST", "/v5/account/set-margin-mode", {"setMarginMode": "ISOLATED_MARGIN"})

    # trades
    def _fill(self, link: str, wait_s: float = 10.0) -> dict:
        t0 = self.now()
        while True:
            o = self.order(link)
            if o and o["status"] in ("Filled", "PartiallyFilledCanceled", "Cancelled", "Rejected", "Deactivated"):
                return o
            if self.now() - t0 > wait_s:
                return o or {"status": "unknown", "qty": 0.0, "px": 0.0, "fee": 0.0}
            self.sleep(0.5)

    def open_short(self, symbol: str, usd: float, link: str) -> dict:
        self.setup(symbol)
        px = self.last_price(symbol)
        step, mn, mnot = self.lot(symbol)
        if px <= 0:
            raise LiveError(f"bybit {symbol}: no price")
        qty = floor_step(usd / px, step)
        if qty < mn or qty * px < mnot:
            raise LiveError(f"bybit {symbol}: ${usd:.2f} is below the minimum order (qty {mn}, ${mnot})")
        try:
            self._order({"category": "linear", "symbol": symbol, "side": "Sell", "orderType": "Market",
                         "qty": f"{qty:.12g}", "orderLinkId": link})
        except LiveError:
            if not self.order(link):   # sent or not? the client id answers it
                raise
        o = self._fill(link)
        o["units"] = o["qty"]
        return o

    def cover(self, symbol: str, link: str) -> dict:
        qty = self.short_qty(symbol)
        if qty <= 0:
            return {"status": "flat", "qty": 0.0, "px": 0.0, "fee": 0.0, "units": 0.0}
        try:
            self._order({"category": "linear", "symbol": symbol, "side": "Buy", "orderType": "Market",
                         "qty": f"{qty:.12g}", "reduceOnly": True, "orderLinkId": link})
        except LiveError:
            if not self.order(link):
                raise
        o = self._fill(link)
        o["units"] = o["qty"]
        return o

    def last_close(self, symbol: str, since_ts: float) -> dict | None:
        """Closes of this symbol since since_ts from Bybit's closed-P&L record (a short closed in the app):
        size-weighted exit price, units and close fees; None if Bybit lists none."""
        d = self._req("GET", "/v5/position/closed-pnl", {"category": "linear", "symbol": symbol,
                                                          "startTime": int(since_ts * 1000), "limit": 50})
        rows = d.get("list") or []
        units = sum(_f(x.get("closedSize")) for x in rows)
        if units <= 0:
            return None
        return {"status": "closed_outside", "units": units, "qty": units,
                "px": sum(_f(x.get("cumExitValue")) for x in rows) / units,
                "fee": sum(_f(x.get("closeFee")) for x in rows)}


# ---------------------------------------------------------------- Gate v4 futures
class GateLive:
    name = "gate"
    HOST = "https://api.gateio.ws"
    P = "/api/v4"

    def __init__(self, key: str, secret: str, client=None, now=time.time, sleep=time.sleep):
        self.key, self.secret = key, secret
        self.c = client or httpx.Client(timeout=10)
        self.now, self.sleep = now, sleep

    def _req(self, method: str, path: str, query: dict | None = None, body: dict | None = None):
        qs = urlencode(query or {})
        b = json.dumps(body, separators=(",", ":")) if body is not None else ""
        ts = str(int(self.now()))
        s = "\n".join([method, self.P + path, qs, hashlib.sha512(b.encode()).hexdigest(), ts])
        sign = hmac.new(self.secret.encode(), s.encode(), hashlib.sha512).hexdigest()
        h = {"KEY": self.key, "Timestamp": ts, "SIGN": sign, "Content-Type": "application/json", "Accept": "application/json"}
        url = self.HOST + self.P + path + (f"?{qs}" if qs else "")
        r = self.c.request(method, url, headers=h, content=b or None)
        try:
            d = r.json()
        except Exception:
            raise LiveError(f"gate {path}: HTTP {r.status_code} {r.text[:200]}")
        if r.status_code >= 300:
            raise LiveError(f"gate {path}: HTTP {r.status_code} {d.get('label') if isinstance(d, dict) else ''} "
                            f"{d.get('message') if isinstance(d, dict) else d}")
        return d

    def equity(self) -> float:
        return _f(self._req("GET", "/futures/usdt/accounts").get("total"))

    def available(self) -> float:
        """USDT free for new margin in the futures account."""
        return _f(self._req("GET", "/futures/usdt/accounts").get("available"))

    def dual_mode(self) -> bool:
        return bool(self._req("GET", "/futures/usdt/accounts").get("in_dual_mode"))

    def contract(self, symbol: str) -> dict:
        return self._req("GET", f"/futures/usdt/contracts/{symbol}")

    def short_qty(self, symbol: str) -> int:
        """Open short size in contracts."""
        try:
            p = self._req("GET", f"/futures/usdt/positions/{symbol}")
        except LiveError:
            return 0
        sz = int(_f(p.get("size")))
        return -sz if sz < 0 else 0

    def setup(self, symbol: str) -> None:
        self._req("POST", f"/futures/usdt/positions/{symbol}/leverage", {"leverage": "1"})   # >0 = isolated

    def order_by_text(self, symbol: str, text: str) -> dict | None:
        for st in ("finished", "open"):
            for o in self._req("GET", "/futures/usdt/orders", {"contract": symbol, "status": st, "limit": 100}) or []:
                if o.get("text") == text:
                    return o
        return None

    def find(self, symbol: str, link: str) -> dict | None:
        o = self.order_by_text(symbol, "t-" + link)
        return self._result(o, _f(self.contract(symbol).get("quanto_multiplier"), 1.0)) if o else None

    def _fees(self, oid) -> float:
        try:
            return sum(abs(_f(t.get("fee"))) for t in self._req("GET", "/futures/usdt/my_trades", {"order": oid}) or [])
        except LiveError:
            return 0.0

    def _result(self, o: dict, qm: float) -> dict:
        filled = abs(int(_f(o.get("size")))) - abs(int(_f(o.get("left"))))
        return {"status": o.get("finish_as") or o.get("status"), "qty": float(filled), "px": _f(o.get("fill_price")),
                "fee": self._fees(o.get("id")), "id": o.get("id"), "units": filled * qm}

    def _send(self, symbol: str, size: int, text: str, reduce: bool) -> dict:
        body = {"contract": symbol, "size": size, "price": "0", "tif": "ioc", "text": text}
        if reduce:
            body["reduce_only"] = True
        try:
            return self._req("POST", "/futures/usdt/orders", body=body)
        except LiveError:
            o = self.order_by_text(symbol, text)
            if not o:
                raise
            return o

    def open_short(self, symbol: str, usd: float, link: str) -> dict:
        c = self.contract(symbol)
        qm, px = _f(c.get("quanto_multiplier"), 1.0), _f(c.get("last_price"))
        if px <= 0:
            raise LiveError(f"gate {symbol}: no price")
        if self.dual_mode():   # positions/{contract} and reduce-only covers assume single (one-way) mode
            raise LiveError("gate futures account is in dual (hedge) mode: switch it to single mode")
        n = int(usd / (px * qm))
        if n < max(1, int(_f(c.get("order_size_min"), 1))):
            raise LiveError(f"gate {symbol}: ${usd:.2f} is below one contract (${px * qm:.2f})")
        self.setup(symbol)
        return self._result(self._send(symbol, -n, "t-" + link, False), qm)

    def cover(self, symbol: str, link: str) -> dict:
        n = self.short_qty(symbol)
        if n <= 0:
            return {"status": "flat", "qty": 0.0, "px": 0.0, "fee": 0.0, "units": 0.0}
        qm = _f(self.contract(symbol).get("quanto_multiplier"), 1.0)
        return self._result(self._send(symbol, n, "t-" + link, True), qm)


def venues_from_env(env=os.environ, client=None) -> dict:
    out = {}
    if env.get("BYBIT_API_KEY") and env.get("BYBIT_API_SECRET"):
        out["bybit"] = BybitLive(env["BYBIT_API_KEY"], env["BYBIT_API_SECRET"], client=client)
    if env.get("BYBIT_OLD_API_KEY") and env.get("BYBIT_OLD_API_SECRET"):   # previous Bybit account: covers only
        out["bybit_old"] = BybitLive(env["BYBIT_OLD_API_KEY"], env["BYBIT_OLD_API_SECRET"], client=client)
        out["bybit_old"].name = "bybit_old"
    if env.get("GATE_API_KEY") and env.get("GATE_API_SECRET"):
        out["gate"] = GateLive(env["GATE_API_KEY"], env["GATE_API_SECRET"], client=client)
    return out


# ---------------------------------------------------------------- the mirror
class LiveBook:
    def __init__(self, cfg, store, venues: dict | None = None, env=os.environ, now=time.time, arm: bool = False,
                 copy_flag=None):
        self.cfg, self.s, self.now = cfg, store, now
        self.copy_flag = copy_flag or bybit_copy_flag
        self.real = env.get("SB_LIVE_CONFIRM") == LIVE_CONFIRM
        self.venues = venues if venues is not None else (venues_from_env(env) if self.real else {})
        self.vault_mode = bool(getattr(cfg, "vault", 0))
        self.order = ["bybit"] if self.vault_mode else [v for v in cfg.names("live_venues")]
        if self.vault_mode:   # the vault's capital sits on Bybit only (ADR 0014)
            self.venues = {k: v for k, v in self.venues.items() if k == "bybit"}
        with self.s.lock:
            self.s.db.executescript(SCHEMA)
        if arm and self.s.get("live_armed_ts") is None:
            self.s.put("live_armed_ts", self.now())

    @property
    def mode(self) -> str:
        return "real" if self.real else "dry"

    def rows(self, where: str = "1=1", args=()):
        return self.s.q(f"SELECT * FROM live_positions WHERE {where} ORDER BY id", args)

    def nav(self) -> float | None:
        if self.vault_mode:   # vault NAV net of queued exits, from the last vault pass (shortbook/vault.py)
            from .vault import sizing_nav
            v = sizing_nav(self.s, 2 * self.cfg.vault_report_s, self.now())
            if v is None:
                raise LiveError("vault NAV missing or stale: no new shorts")
            return v
        if not self.real:
            closed = sum(r["pnl_usd"] or 0 for r in self.rows("status='dry_closed'"))
            return self.cfg.live_cash_usd + closed
        tot = 0.0
        names = list(self.order)
        if "bybit_old" in self.venues and self.rows("venue='bybit_old' AND status IN ('open','opening','closing')"):
            names.append("bybit_old")   # the old account still holds a short: its equity stays in NAV until covered
        for name in names:
            v = self.venues.get(name)
            if v:
                tot += v.equity()     # raises: no NAV this pass, no new shorts
        return tot

    def pick(self, perps: dict) -> str | None:
        for name in self.order:
            if name in perps and (name in self.venues or not self.real):
                return name
        return None

    def pick_copy(self, perps: dict) -> tuple[str | None, str | None]:
        """pick() plus the copy-trading rule: (venue, note). A Bybit symbol that followers can't copy goes to the
        next venue (live_noncopy 'gate'), stays on Bybit ('bybit') or is skipped ('skip')."""
        venue = self.pick(perps)
        if venue != "bybit" or not self.cfg.live_copy_check:
            return venue, None
        sym = (perps.get("bybit") or {}).get("symbol")
        v = self.venues.get("bybit")
        try:
            flag = v.copy_flag(sym) if v is not None and hasattr(v, "copy_flag") else self.copy_flag(sym)
        except Exception:
            flag = None
        if flag in COPYABLE:
            return venue, None
        note = f"bybit copyTrading={flag}"
        rule = (self.cfg.live_noncopy or "gate").lower()
        if rule == "bybit":
            return venue, note + ": traded anyway, followers miss it"
        if rule == "gate":
            for name in self.order:
                if name != "bybit" and name in perps and (name in self.venues or not self.real):
                    return name, note + f": sent to {name}"
        return None, note + ": not copyable, skipped"

    def halted(self) -> bool:
        return bool(self.s.get("live_halt"))

    # one pass ----------------------------------------------------------
    def sync(self) -> None:
        self._reconcile()
        self._covers()
        if self.halted():
            return
        try:
            nav = self.nav()
        except Exception as e:
            self.s.event("live_error", step="nav", error=str(e)[:300])
            log.warning("live nav failed: %s", e)
            return
        self.s.put("live_nav_real", nav)
        if not self.vault_mode and nav is not None:
            nav = nav + self.offset()   # book NAV: money Jerome took out (live-transfer) still counts for sizing
        self.s.put("live_nav", nav)
        if self.vault_mode and nav < self.cfg.live_min_nav_usd:
            return   # a vault with little or no capital opens nothing; deposits later resume it without a halt
        if nav is not None and nav < self.cfg.live_min_nav_usd:   # floor on book NAV: losses halt, recorded moves don't
            self.s.put("live_halt", f"NAV ${nav:,.2f} below ${self.cfg.live_min_nav_usd:,.0f}")
            self.s.event("live_halt", nav=nav, real=self.s.get("live_nav_real"))
            log.warning("LIVE HALT: NAV %.2f below floor", nav)
            return
        self._opens(nav)

    def _target(self, nav, open_usd, perps, venue) -> float:
        room = nav * self.cfg.live_gross_cap_pct / 100 - open_usd
        if self.vault_mode:   # no dollar cap; at most live_oi_cap_pct of the venue's open interest
            oi = (perps.get(venue) or {}).get("oi_usd") if venue else None
            oi_cap = oi * self.cfg.live_oi_cap_pct / 100 if oi else 0.0
            return min(nav * self.cfg.live_trade_pct / 100, room, oi_cap)
        cap = self.cfg.live_max_trade_usd if self.cfg.live_max_trade_usd > 0 else float("inf")
        return min(nav * self.cfg.live_trade_pct / 100, cap, room)

    def test_trade(self, venue: str = "bybit", symbol: str = "DOGEUSDT", usd: float = 6.0) -> dict:
        """Real round trip to check the live path (12-23, after the DIA free-margin bug): prints the size the bot
        would give the next short on `venue` through the same NAV / cap / free-margin code as a real entry, then
        shorts $usd of `symbol` and covers it at once. Writes no live row and no P&L (one live_test event only)."""
        if not self.real or venue not in self.venues:
            raise LiveError("needs SB_LIVE_CONFIRM and keys for " + venue)
        v = self.venues[venue]
        if v.short_qty(symbol) > 0:
            raise LiveError(f"{symbol} already has a short on {venue}: pick another symbol")
        nav_real = self.nav()
        nav = nav_real + (0.0 if self.vault_mode else self.offset())
        open_usd = sum(r["usd"] or 0 for r in self.rows("status IN ('open','opening','closing','dry')"))
        target = self._target(nav, open_usd, {}, venue)
        free = v.available() if hasattr(v, "available") else None
        sized, fnote = self._fit_free(venue, target)
        out = {"book_nav": nav, "real_nav": nav_real, "open_usd": open_usd, "target_usd": target,
               "free_margin_read": free, "next_short_usd": sized, "size_note": fnote,
               "would_skip": sized < self.cfg.live_min_trade_usd}
        tag = f"sbtest{int(self.now())}"
        try:
            out["open"] = v.open_short(symbol, usd, tag + "o")
        finally:
            for i in range(4):   # never leave the test short open
                try:
                    out["close"] = v.cover(symbol, tag + f"c{i}")
                    if v.short_qty(symbol) <= 0:
                        break
                except Exception as e:
                    out["close_error"] = str(e)[:200]
                time.sleep(2)
            out["left_open_qty"] = v.short_qty(symbol)
            if out["left_open_qty"] > 0:
                log.error("LIVE TEST: %s short left open on %s, close it by hand", symbol, venue)
            o, c = out.get("open") or {}, out.get("close") or {}
            if o.get("units") and c.get("px"):
                out["test_pnl_usd"] = o["units"] * (o["px"] - c["px"]) - (o.get("fee") or 0) - (c.get("fee") or 0)
            self.s.event("live_test", venue=venue, symbol=symbol, **{k: out.get(k) for k in
                         ("next_short_usd", "free_margin_read", "left_open_qty", "test_pnl_usd")})
        return out

    def _opens(self, nav: float) -> None:
        now = self.now()
        armed = float(self.s.get("live_armed_ts") or now)
        known = {r["paper_id"] for r in self.rows()}
        open_usd = sum(r["usd"] or 0 for r in self.rows("status IN ('open','opening','closing','dry')"))
        for p in self.s.q("SELECT p.*, l.data AS ld FROM positions p JOIN listings l ON l.id = p.listing_id "
                          "WHERE p.status='open' ORDER BY p.id"):
            if p["id"] in known or p["entry_ts"] < armed or now - p["entry_ts"] > self.cfg.live_max_lag_s:
                continue
            perps = (json.loads(p["ld"] or "{}").get("perps")) or {}
            venue, cnote = (self.pick(perps), None) if self.vault_mode else self.pick_copy(perps)
            usd = self._target(nav, open_usd, perps, venue)
            base = dict(paper_id=p["id"], base=p["base"], due=p["due_ts"])
            if not venue:
                self._insert(**base, venue=None, symbol=None, status="skipped", usd=0, note=cnote or "no Bybit/Gate perp")
                continue
            sym = perps[venue].get("symbol")
            if self.real and venue in self.venues:   # 1x isolated: margin = notional, so never above the venue's free cash
                usd, fnote = self._fit_free(venue, usd)
                cnote = "; ".join(x for x in (cnote, fnote) if x) or None
            if usd < self.cfg.live_min_trade_usd:
                self._insert(**base, venue=venue, symbol=sym, status="skipped", usd=0, note=f"size ${usd:.2f} too small")
                continue
            link = f"sb{p['id']}o"
            if not self.real:
                px = (perps[venue].get("price") or p["entry_px"])
                self._insert(**base, venue=venue, symbol=sym, status="dry", usd=usd, link=link, px=px,
                             units=usd / px if px else 0, note="dry run: no order" + (f"; {cnote}" if cnote else ""))
                self.s.event("live_dry_open", base=p["base"], venue=venue, symbol=sym, usd=usd)
                log.info("LIVE DRY short %s $%.2f on %s %s", p["base"], usd, venue, sym)
                open_usd += usd
                continue
            rid = self._insert(**base, venue=venue, symbol=sym, status="opening", usd=usd, link=link, note=cnote)
            open_usd += usd
            try:
                o = self.venues[venue].open_short(sym, usd, link)
            except Exception as e:
                self.s.x("UPDATE live_positions SET status='failed', note=? WHERE id=?", (str(e)[:300], rid))
                self.s.event("live_error", step="open", base=p["base"], venue=venue, error=str(e)[:300])
                log.warning("LIVE open %s failed: %s", p["base"], e)
                open_usd -= usd
                continue
            self._opened(rid, o)

    def _fit_free(self, venue: str, usd: float) -> tuple[float, str | None]:
        v = self.venues[venue]
        if not hasattr(v, "available"):
            return usd, None
        try:
            raw = v.available()
        except Exception as e:
            raw, err = None, str(e)[:200]
        else:
            err = None if raw > 0 else f"read {raw}"
        if err:   # a bad read never sizes a short to $0 in silence: logged loudly, trade left to the venue's own check
            self.s.event("live_error", step="free_margin", venue=venue, error=err)
            log.error("LIVE free margin read failed on %s (%s): sending at full size, venue checks margin", venue, err)
            return usd, f"free margin unread on {venue} ({err[:80]})"
        free = raw * FREE_USE
        if usd <= free:
            return usd, None
        return max(free, 0.0), f"cut to {venue} free margin ${free:,.2f} (was ${usd:,.2f})"

    # recorded capital moves ------------------------------------------------
    def offset(self) -> float:
        return float(self.s.get("live_nav_offset") or 0.0)

    def transfer(self, withdraw_usd: float = 0.0, deposit_usd: float = 0.0, venue: str | None = None,
                 note: str | None = None) -> dict:
        """Record money moved out of (or back into) the live accounts by hand. Withdrawals are added back to
        live NAV for sizing and the floor, so the book keeps sizing off its own NAV; deposits undo that."""
        amt = float(withdraw_usd or 0) - float(deposit_usd or 0)
        if amt == 0:
            raise ValueError("give --withdraw or --deposit")
        new = round(self.offset() + amt, 2)
        self.s.put("live_nav_offset", new)
        self.s.event("live_transfer", usd=-amt, venue=venue, note=note, offset=new)
        log.info("live transfer %+.2f (%s) -> offset %.2f", -amt, venue, new)
        return self.status()

    def _insert(self, paper_id, base, due, venue, symbol, status, usd, link=None, px=None, units=None, note=None) -> int:
        return self.s.x("INSERT OR IGNORE INTO live_positions (paper_id, base, venue, symbol, status, usd, units, "
                        "entry_px, entry_ts, due_ts, link_open, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        (paper_id, base, venue, symbol, status, usd, units, px, self.now(), due, link, note))

    def _opened(self, rid: int, o: dict) -> None:
        if not o or o.get("qty", 0) <= 0:
            self.s.x("UPDATE live_positions SET status='failed', note=? WHERE id=?",
                     (f"no fill: {json.dumps(o, default=str)[:250]}", rid))
            self.s.event("live_error", step="open", row=rid, error="no fill")
            return
        self.s.x("UPDATE live_positions SET status='open', qty=?, units=?, entry_px=?, entry_fee=?, usd=? WHERE id=?",
                 (o["qty"], o["units"], o["px"], o["fee"], o["units"] * o["px"], rid))
        r = self.rows("id=?", (rid,))[0]
        self.s.event("live_open", base=r["base"], venue=r["venue"], symbol=r["symbol"], px=o["px"], units=o["units"])
        log.info("LIVE SHORT %s %s %.6g units @ %.6g", r["base"], r["venue"], o["units"], o["px"])

    def _reconcile(self) -> None:
        """Rows left 'opening' / 'closing' by a crash: ask the venue what happened to the client order id."""
        for r in self.rows("status IN ('opening','closing')"):
            v = self.venues.get(r["venue"])
            if not v:
                continue
            try:
                if r["status"] == "opening":
                    o = v.find(r["symbol"], r["link_open"])
                    self._opened(r["id"], o) if o else self.s.x(
                        "UPDATE live_positions SET status='failed', note='order never reached the venue' WHERE id=?", (r["id"],))
                else:
                    self._cover(r)   # reduce-only on whatever is still short
            except Exception as e:
                self.s.event("live_error", step="reconcile", row=r["id"], error=str(e)[:300])

    def _covers(self, force: bool = False) -> None:
        now = self.now()
        paper = {p["id"]: p for p in self.s.q("SELECT id, status, exit_px FROM positions")}
        for r in self.rows("status IN ('open','dry')"):
            p = paper.get(r["paper_id"])
            if force or now >= (r["due_ts"] or 0) or (p and p["status"] == "closed"):
                if r["status"] == "dry":
                    px = (p["exit_px"] if p and p["exit_px"] else r["entry_px"]) or 0
                    pnl = (r["entry_px"] - px) * (r["units"] or 0) - (r["usd"] or 0) * 0.002 if px else 0
                    self.s.x("UPDATE live_positions SET status='dry_closed', exit_px=?, exit_ts=?, pnl_usd=? WHERE id=?",
                             (px, now, pnl, r["id"]))
                    self.s.event("live_dry_close", base=r["base"], pnl_usd=pnl)
                    continue
                self._cover(r)

    def _cover(self, r) -> None:
        v = self.venues.get(r["venue"])
        if not v:
            self.s.event("live_error", step="cover", row=r["id"], error=f"no keys for {r['venue']}")
            return
        link = r["link_close"] or f"sb{r['paper_id']}c{int(self.now())}"
        self.s.x("UPDATE live_positions SET status='closing', link_close=? WHERE id=?", (link, r["id"]))
        try:
            o = v.cover(r["symbol"], link)
        except Exception as e:
            self.s.event("live_error", step="cover", base=r["base"], error=str(e)[:300])
            log.warning("LIVE cover %s failed: %s", r["base"], e)
            self.s.x("UPDATE live_positions SET link_close=NULL WHERE id=?", (r["id"],))   # retry with a fresh id
            return
        note = None
        if o.get("status") == "flat" and hasattr(v, "last_close"):
            try:   # already flat: closed by hand in the app, so book Bybit's own record of that close
                lc = v.last_close(r["symbol"], r["entry_ts"] or 0)
            except Exception as e:
                lc = None
                self.s.event("live_error", step="last_close", base=r["base"], error=str(e)[:300])
            if lc:
                o, note = lc, "closed outside the bot (Bybit closed-P&L record)"
        left = v.short_qty(r["symbol"])
        if left > 0:
            self.s.x("UPDATE live_positions SET link_close=NULL, note=? WHERE id=?", (f"partly covered, {left} left", r["id"]))
            return   # stays 'closing'; the next pass covers the rest
        units, px = o.get("units") or r["units"] or 0, o.get("px") or 0
        pnl = (r["entry_px"] - px) * units - (r["entry_fee"] or 0) - (o.get("fee") or 0) if px else None
        self.s.x("UPDATE live_positions SET status='closed', exit_px=?, exit_fee=?, exit_ts=?, pnl_usd=?, "
                 "note=COALESCE(?, note) WHERE id=?", (px, o.get("fee"), self.now(), pnl, note, r["id"]))
        self.s.event("live_close", base=r["base"], venue=r["venue"], px=px, pnl_usd=pnl)
        log.info("LIVE COVER %s @ %.6g: %s USD (excl. funding)", r["base"], px, f"{pnl:+.2f}" if pnl is not None else "?")

    # commands ----------------------------------------------------------
    def stop(self) -> dict:
        """Kill switch: no new shorts, cover every live short now."""
        self.s.put("live_halt", "live-stop")
        self.s.event("live_stop")
        self._reconcile()
        self._covers(force=True)
        return self.status()

    def close(self, base: str) -> dict:
        """Cover ONE live short now (reduce-only market order) and book it. The paper position, the other live
        shorts and the rules are untouched. If the short was already closed in the app, Bybit's closed-P&L
        record is booked instead. A failed order leaves the row 'closing' and the running book retries it."""
        rows = self.rows("UPPER(base)=? AND status IN ('open','closing')", (base.upper(),))
        if not rows:
            return {"error": f"no open live short for {base.upper()}", **self.status()}
        self.s.event("live_close_manual", base=base.upper())
        for r in rows:
            self._cover(r)
        return {"closed": [dict(r) for r in self.rows("UPPER(base)=?", (base.upper(),))], **self.status()}

    def rehome(self) -> dict:
        """Account switch: every open Bybit live short is relabelled 'bybit_old', so it is covered (at its due
        time) with the old account's key (BYBIT_OLD_API_KEY/SECRET) while new shorts use the new BYBIT_API_KEY.
        Same table, same history."""
        rows = self.rows("venue='bybit' AND status IN ('open','opening','closing')")
        for r in rows:
            self.s.x(f"UPDATE live_positions SET venue='bybit_old', note=COALESCE(note || '; ', '') || ? WHERE id=?",
                     ("moved to bybit_old at the copy-account switch", r["id"]))
        self.s.event("live_rehome", rows=[r["base"] for r in rows])
        return {"rehomed": [r["base"] for r in rows], **self.status()}

    def resume(self) -> dict:
        self.s.put("live_halt", None)
        self.s.put("live_armed_ts", self.now())   # never back-fill shorts opened while halted
        self.s.event("live_resume")
        return self.status()

    def status(self) -> dict:
        rows = [dict(r) for r in self.rows()]
        closed = [r for r in rows if r["status"] in ("closed", "dry_closed") and r["pnl_usd"] is not None]
        return {"mode": self.mode, "vault_mode": self.vault_mode, "venues": sorted(self.venues), "halt": self.s.get("live_halt"),
                "nav_usd": self.s.get("live_nav"), "nav_real_usd": self.s.get("live_nav_real"),
                "nav_offset_usd": self.offset(), "armed_ts": self.s.get("live_armed_ts"),
                "open": [r for r in rows if r["status"] in ("open", "opening", "closing", "dry")],
                "closed_pnl_usd_excl_funding": round(sum(r["pnl_usd"] for r in closed), 2), "rows": rows[-50:]}
