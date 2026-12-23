"""python -m shortbook run | status | report [--json] | market [--json] | leverage [--json] | check

run     the paper book (detector + positions + equity) with a /health endpoint
status  heartbeat, NAV, open positions, pending listings
report  results by group vs the research expectation, closed trades, skip reasons
leverage  live 1x/2x/3x/4x return profiles on the book's own shorts
market  every listing's price path: picks vs skips vs shorting every listing vs buying every listing
check   which exchange endpoints answer from this machine (run it once after the first deploy)

Live mirror (shortbook/live.py, REAL MONEY when SB_LIVE=1 and SB_LIVE_CONFIRM are set):
live-test [SYMBOL] [--venue bybit] [--test-usd 6]  REAL tiny short + cover, prints the next short's size
live-check   keys, equity and margin mode on Bybit / Gate (reads only, no orders)
live-setup   put the Bybit unified account in ISOLATED_MARGIN (one-off, no orders)
live-rehome  account switch: open Bybit live shorts are covered later with BYBIT_OLD_API_KEY (no orders now)
live-status  live NAV, halt state, open and closed live shorts
live-stop    KILL SWITCH: no new live shorts, cover every live short now (reduce-only market orders)
live-transfer --withdraw USD [--venue gate] [--note ..]  record money taken out of a live account by hand
             (added back to live NAV for sizing + the floor); --deposit USD when it goes back in
live-close BASE  cover one live short now and book it (or book a close already done in the Bybit app)
live-resume  clear the halt; shorts the paper book opened while halted are not copied

Vault mode (shortbook/vault.py, SB_VAULT=1; REAL MONEY only with SB_VAULT_CONFIRM and SB_LIVE_CONFIRM):
vault-check  vault state on Base, Bybit mark (equity, funding wallet, close cost), keys present (reads only)
vault-status last vault pass (NAV reported, landed, withdrawn, sent) and the cash-move journal"""
from __future__ import annotations
import argparse, collections, json, logging, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .book import Book
from .config import Config
from .http import Http
from .store import Store
from . import leverage, market, live as livemod, vault as vaultmod
from .venues import LISTING, PERPS, SpotAges, BinanceSpot

EXPECTED = {"B upbit": 13.3, "B binance": 16.7, "A upbit": 29.5, "B coinbase": 6.0, "all": 14.3,  # research, % per trade
            # R3 book (12-06 expansion, step 12): B Bithumb new-only trades, A tier-1 adds (combined, 43 trades)
            "B bithumb": 8.3, "A binance": 7.0, "A okx": 7.0, "A bithumb": 7.0, "A kraken": 7.0}
# 12-07: research per group for an extra book. R3 = the 12-06 expansion run, each group on its own, shortable on
# Bybit+Gate at the listing hour, 7-day short net of funding, 2024H2-2026H2 (results_1206.txt); the R3 set as a whole
# (overlaps counted once) was +10.5% per trade, 152/yr (s1_compare step 12).
BOOK_EXPECTED = {"r3": {"B upbit": 11.2, "B binance": 9.3, "B bithumb": 8.4, "A upbit": 33.0, "A binance": 13.5,
                        "A okx": 12.0, "A bithumb": 15.2, "A kraken": 9.7, "all": 10.5}}


def expected(cfg: Config) -> dict:
    return BOOK_EXPECTED.get(cfg.book or "", EXPECTED)


def about(cfg: Config) -> str:
    """The strategy line on the dashboard, from the book's own groups and venues."""
    nm = lambda v: {"okx": "OKX", "mexc": "MEXC"}.get(v, v.capitalize())
    gs = sorted(cfg.group_set(), key=lambda g: (g[0] != "B", g[1]))
    b = ", ".join(nm(v) for k, v in gs if k == "B")
    a = ", ".join(nm(v) for k, v in gs if k == "A")
    ven = "/".join(nm(v) for v in (cfg.names("trade_venues") or cfg.names("perp_venues")))
    parts = []
    if b:
        parts.append(f"tokens that already traded elsewhere (B) listing on {b}")
    if a:
        parts.append(f"brand-new tokens (A) listing first on {a}")
    return (f"Short new CEX listings of {' and '.join(parts)} at the listing hour, cover after 7 days; "
            f"perps on {ven}." + (" Paper only." if cfg.book else ""))


def build(cfg: Config, http: Http | None = None) -> Book:
    http = http or Http()
    listing = {n: LISTING[n](http) for n in cfg.names("listing_venues") if n in LISTING}
    perps = {n: PERPS[n](http) for n in cfg.names("perp_venues") if n in PERPS}
    book = Book(cfg, Store(cfg.db_path), listing, perps, ages=SpotAges(http), spot_age=BinanceSpot(http))
    book.live = livemod.LiveBook(cfg, book.s, arm=True) if cfg.live else None
    book.vault = vaultmod.VaultSync(cfg, book.s) if cfg.vault else None
    return book


def vault_check(cfg: Config, env=None) -> dict:
    """Reads only: vault state, the Bybit mark, which keys are present. Never sends or withdraws."""
    import os
    env = os.environ if env is None else env
    out = {"SB_VAULT": env.get("SB_VAULT", "0"), "confirm_set": env.get("SB_VAULT_CONFIRM") == vaultmod.VAULT_CONFIRM,
           "vault": cfg.vault_address or "unset (SB_VAULT_ADDRESS)", "chain_id": cfg.vault_chain_id,
           "deposit_address": cfg.vault_deposit_address or "unset (SB_VAULT_DEPOSIT_ADDRESS)",
           "keys": {k: bool(env.get(k)) for k in ("VAULT_REPORTER_KEY", "VAULT_OPERATOR_KEY", "BYBIT_API_KEY",
                                                   "BYBIT_WD_API_KEY")}}
    vs = vaultmod.VaultSync(cfg, Store(":memory:"), env=env)
    for k in ("VAULT_REPORTER_KEY", "VAULT_OPERATOR_KEY"):
        if env.get(k):
            try:
                out[k.lower().replace("_key", "_address")] = vaultmod.address_of(env[k])
            except Exception as e:
                out[k.lower() + "_error"] = str(e)[:200]
    if vs.chain:
        try:
            out["vault_state"] = vs.chain.state()["usd"]
        except Exception as e:
            out["vault_error"] = str(e)[:300]
    if vs.bybit:
        try:
            out["bybit_mark"] = vs.mark()
        except Exception as e:
            out["bybit_error"] = str(e)[:300]
    if vs.bybit_wd:
        try:
            out["wd_transferable_usdc"] = vs.bybit_wd.transferable("USDC")
        except Exception as e:
            out["wd_error"] = str(e)[:300]
    return out


def live_check(env=None) -> dict:
    import os
    env = os.environ if env is None else env
    out = {"confirm_set": env.get("SB_LIVE_CONFIRM") == livemod.LIVE_CONFIRM, "SB_LIVE": env.get("SB_LIVE", "0")}
    vs = livemod.venues_from_env(env)
    out["keys"] = sorted(vs) or "none (set BYBIT_API_KEY/SECRET and GATE_API_KEY/SECRET as Fly secrets)"
    for name, v in vs.items():
        try:
            out[f"{name}_equity_usd"] = v.equity()
            if name.startswith("bybit"):
                a = v.account()
                out[f"{name}_margin_mode"] = a.get("marginMode")
                out[f"{name}_unified_status"] = a.get("unifiedMarginStatus")
                out[f"{name}_btc_price"] = v.last_price("BTCUSDT")
                out[f"{name}_btc_copytrading"] = v.copy_flag("BTCUSDT")
                w = v.wallet_raw()
                out[f"{name}_raw_totalAvailableBalance"] = w.get("totalAvailableBalance")
                out[f"{name}_raw_usdt"] = {k: c.get(k) for c in w.get("coin") or [] if c.get("coin") == "USDT"
                                           for k in ("walletBalance", "totalPositionIM", "totalOrderIM", "equity")}
            else:
                out["gate_btc_price"] = float(v.contract("BTC_USDT").get("last_price") or 0)
                out["gate_dual_mode"] = v.dual_mode()
            if hasattr(v, "available"):
                out[f"{name}_free_margin_bot"] = v.available()   # what live sizing caps each new short at (x0.97)
        except Exception as e:
            out[f"{name}_error"] = str(e)[:300]
    return out


def _ts(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(t)) if t else "-"


def status(book: Book) -> dict:
    s, now = book.s, time.time()
    hb = s.get("heartbeat")
    return {
        "heartbeat_age_s": round(now - hb) if hb else None,
        "started": _ts(s.get("started")),
        "nav_usd": round(book.nav(), 2), "cash_usd": round(float(s.get("cash")), 2),
        "baselines": {r["k"][9:]: _ts(json.loads(r["v"])) for r in s.q("SELECT k, v FROM state WHERE k LIKE 'baseline:%'")},
        "markets_known": {r["venue"]: r["n"] for r in s.q("SELECT venue, COUNT(*) n FROM markets GROUP BY venue")},
        "pending": [dict(venue=r["venue"], base=r["base"], seen=_ts(r["seen_ts"])) for r in s.q("SELECT * FROM listings WHERE status='pending'")],
        "open": [dict(base=p["base"], group=p["group_name"], venue=p["venue"], size_usd=round(p["size_usd"]),
                      entry=p["entry_px"], last=p["last_px"], funding_usd=round(p["funding_usd"] or 0, 2),
                      unrealized_usd=round(book.unrealized(p), 2), opened=_ts(p["entry_ts"]), due=_ts(p["due_ts"]))
                 for p in book.open_positions()],
        "recent_errors": [dict(ts=_ts(r["ts"]), **json.loads(r["data"])) for r in s.q("SELECT * FROM events WHERE kind='loop_error' ORDER BY ts DESC LIMIT 5")],
        "venues_down": [dict(v, since=_ts(v["since_ts"])) for v in book.venues_down()],
        "venue_events": [dict(ts=_ts(r["ts"]), kind=r["kind"], **json.loads(r["data"])) for r in s.q("SELECT * FROM events WHERE kind IN ('venue_down','venue_up') ORDER BY ts DESC LIMIT 10")],
    }


def report(book: Book) -> dict:
    s = book.s
    closed = s.q("SELECT * FROM positions WHERE status='closed' ORDER BY exit_ts")
    by = collections.defaultdict(list)
    for p in closed:
        r = p["pnl_usd"] / p["size_usd"] * 100
        by[p["group_name"]].append(r)
        by["all"].append(r)
    groups = {g: {"trades": len(v), "mean_pct": round(sum(v) / len(v), 2), "win_pct": round(100 * sum(x > 0 for x in v) / len(v)),
                  "research_pct": expected(book.cfg).get(g)} for g, v in by.items()}
    eq = s.q("SELECT nav FROM equity ORDER BY ts")
    peak, dd = 0.0, 0.0
    for r in eq:
        peak = max(peak, r["nav"]); dd = min(dd, r["nav"] / peak - 1 if peak else 0)
    start = book.cfg.cash_usd
    listings = collections.Counter((r["venue"], r["status"]) for r in s.q("SELECT venue, status FROM listings"))
    reasons = collections.Counter(r["reason"] for r in s.q("SELECT reason FROM listings WHERE status='skipped'"))
    return {
        "nav_usd": round(book.nav(), 2), "return_pct": round((book.nav() / start - 1) * 100, 2), "max_drawdown_pct": round(dd * 100, 2),
        "by_group": groups,
        "closed": [dict(base=p["base"], group=p["group_name"], venue=p["venue"], size_usd=round(p["size_usd"]),
                        price_pct=round((p["entry_px"] - p["exit_px"]) / p["entry_px"] * 100, 2),
                        funding_usd=round(p["funding_usd"] or 0, 2), fees_usd=round(p["fees_usd"], 2),
                        pnl_usd=round(p["pnl_usd"], 2), opened=_ts(p["entry_ts"]), closed=_ts(p["exit_ts"])) for p in closed[-30:]],
        "listings": {f"{v} {st}": n for (v, st), n in sorted(listings.items())},
        "skip_reasons": dict(reasons.most_common(15)),
        "note": "Research expectation per trade after costs and funding: B upbit +13.3%, B binance +16.7%, A upbit +29.5%, "
                "B coinbase +6.0%, all +14.3%. Judge after 30+ closed trades.",
    }


def check(cfg: Config) -> dict:
    """Probe each venue the way the book uses it."""
    out = {}
    fail = lambda h: "FAILED: " + "; ".join(f"{k}: {e[:120]}" for k, e in h.errors.items() if e)
    for n, cls in LISTING.items():
        http = Http(retries=1)
        m = cls(http).markets()
        out[f"listing {n}"] = f"ok, {len(m)} markets" if m else fail(http)
    for n, cls in PERPS.items():
        http = Http(retries=1)
        p = cls(http)
        cs = p.contracts()
        if not cs:
            out[f"perp {n}"] = fail(http)
            continue
        c = cs.get("BTC") or next(iter(cs.values()))
        q = p.quote(c)
        f = p.funding(c, time.time() - 86400)
        out[f"perp {n}"] = (f"ok, {len(cs)} perps; {c.symbol} price {q.price if q else None}, OI ${q.oi_usd or 0:,.0f}, "
                            f"{len(f)} funding records in 24 h")
    a = SpotAges(Http(retries=1)).ages()
    out["ages gate+okx"] = f"ok, {len(a)} tokens" if a else "FAILED"
    return out


STRATEGY = "Strategy 1: listing shorts"
FEED_EQUITY_POINTS = 500
FEED_CLOSED = 300
FEED_LISTINGS = 120


def feed(book: Book, now: float | None = None) -> dict:
    """Everything the MZF dashboard shows for this program, read-only (`GET /api/feed`)."""
    s, now = book.s, now if now is not None else time.time()
    start = book.cfg.cash_usd
    nav = book.nav()
    hb = s.get("heartbeat")
    rows = s.q("SELECT * FROM positions ORDER BY entry_ts")
    eq = s.q("SELECT ts, nav FROM equity ORDER BY ts")
    peak, dd = 0.0, 0.0
    for r in eq:
        peak = max(peak, r["nav"]); dd = min(dd, r["nav"] / peak - 1 if peak else 0)
    step = max(1, len(eq) // FEED_EQUITY_POINTS)
    points = [[r["ts"], round(r["nav"], 2)] for r in eq[::step]]
    if eq and (not points or points[-1][0] != eq[-1]["ts"]):
        points.append([eq[-1]["ts"], round(eq[-1]["nav"], 2)])
    research = expected(book.cfg)
    groups: dict = {f"{k} {v}": {"open": 0, "closed": 0, "pnl_usd": 0.0, "rets": []}
                    for k, v in sorted(book.cfg.group_set(), key=lambda g: (g[0] != "B", g[1]))}
    for p in rows:
        g = groups.setdefault(p["group_name"], {"open": 0, "closed": 0, "pnl_usd": 0.0, "rets": []})
        if p["status"] == "open":
            g["open"] += 1
            g["pnl_usd"] += book.unrealized(p)
        else:
            g["closed"] += 1
            g["pnl_usd"] += p["pnl_usd"] or 0
            g["rets"].append(100 * (p["pnl_usd"] or 0) / p["size_usd"])
    for name, g in groups.items():
        r = g.pop("rets")
        g.update(pnl_usd=round(g["pnl_usd"], 2), mean_pct=round(sum(r) / len(r), 2) if r else None,
                 win_pct=round(100 * sum(x > 0 for x in r) / len(r)) if r else None, research_pct=research.get(name))

    def pos(p):
        is_open = p["status"] == "open"
        pnl = book.unrealized(p) if is_open else (p["pnl_usd"] or 0)
        px = p["last_px"] if is_open else p["exit_px"]
        return {"id": p["id"], "base": p["base"], "group": p["group_name"], "venue": p["venue"], "symbol": p["symbol"],
                "size_usd": round(p["size_usd"], 2), "entry_px": p["entry_px"], "px": px, "entry_ts": p["entry_ts"],
                "due_ts": p["due_ts"], "exit_ts": p["exit_ts"], "status": p["status"],
                "price_pct": round((p["entry_px"] - px) / p["entry_px"] * 100, 2) if px and p["entry_px"] else None,
                "funding_usd": round(p["funding_usd"] or 0, 2), "fees_usd": round(p["fees_usd"] or 0, 2),
                "pnl_usd": round(pnl, 2), "pnl_pct": round(100 * pnl / p["size_usd"], 2) if p["size_usd"] else None}
    closed = [p for p in rows if p["status"] != "open"]
    listings = s.q("SELECT venue, base, kind, status, reason, seen_ts, trade_ts FROM listings ORDER BY seen_ts DESC LIMIT ?",
                   (FEED_LISTINGS,))
    counts = collections.Counter((r["venue"], r["status"]) for r in s.q("SELECT venue, status FROM listings"))
    return {
        "program": "MZF Short Only", "built_ts": now, "start_usd": start, "nav_usd": round(nav, 2),
        "cash_usd": round(float(s.get("cash")), 2), "return_pct": round((nav / start - 1) * 100, 3) if start else None,
        "max_drawdown_pct": round(dd * 100, 2), "heartbeat_age_s": round(now - hb) if hb else None,
        "healthy": hb is not None and now - hb < book.cfg.watchdog_s, "started_ts": s.get("started"),
        "venues_down": book.venues_down(),
        "book": book.cfg.book or "main",
        "strategies": [{"name": STRATEGY + (f" ({book.cfg.book.upper()} paper book)" if book.cfg.book else ""),
                        "groups": groups, "about": about(book.cfg)}],
        "open": [pos(p) for p in rows if p["status"] == "open"],
        "closed": [pos(p) for p in closed[-FEED_CLOSED:]][::-1], "closed_total": len(closed),
        "equity": points,
        "listings": [dict(r) for r in listings],
        "listing_counts": {f"{v} {st}": n for (v, st), n in sorted(counts.items())},
        "pending": sum(n for (v, st), n in counts.items() if st == "pending"),
        "market": _market(book),
        "leverage": _leverage(book),
    }


def _leverage(book: Book) -> dict | None:
    try:
        return leverage.profiles(book)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


MARKET_TTL_S = 300
_market_cache: dict = {}


def _market(book: Book) -> dict | None:
    """The market analysis, recomputed at most every MARKET_TTL_S (the dashboard polls every 30 s)."""
    t = time.time()
    if _market_cache.get("book") is book and t - _market_cache.get("ts", 0) < MARKET_TTL_S:
        return _market_cache["out"]
    try:
        out = market.analyse(book.s, book.cfg.fee_round_trip_pct)
    except Exception as exc:  # noqa: BLE001
        out = {"error": f"{type(exc).__name__}: {exc}"}
    _market_cache.update(book=book, ts=t, out=out)
    return out


class _Health(BaseHTTPRequestHandler):
    book: Book = None

    def do_GET(self):
        if self.path.split("?")[0] == "/api/feed":  # read-only paper data for the MZF dashboard (private network)
            try:
                body, code = json.dumps(feed(self.book), default=str).encode(), 200
            except Exception as exc:  # noqa: BLE001
                body, code = json.dumps({"error": f"{type(exc).__name__}: {exc}"}).encode(), 500
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        hb = self.book.s.get("heartbeat")
        ok = hb is not None and time.time() - hb < self.book.cfg.watchdog_s
        self.send_response(200 if ok else 503)
        self.end_headers()
        self.wfile.write(json.dumps({"ok": ok, "heartbeat_age_s": round(time.time() - hb) if hb else None}).encode())


class _DualStack(ThreadingHTTPServer):
    """IPv6 and IPv4 on one port: Fly's private network between apps (`<app>.internal`) is IPv6."""
    import socket as _socket
    address_family = _socket.AF_INET6
    daemon_threads = True

    def server_bind(self):
        try:
            self.socket.setsockopt(self._socket.IPPROTO_IPV6, self._socket.IPV6_V6ONLY, 0)
        except (OSError, AttributeError):
            pass
        super().server_bind()


def serve(book: Book, port: int):
    _Health.book = book
    try:
        srv = _DualStack(("::", port), _Health)
    except OSError:  # no IPv6 on this host: IPv4 only
        srv = ThreadingHTTPServer(("0.0.0.0", port), _Health)
    threading.Thread(target=srv.serve_forever, daemon=True, name="health").start()
    return srv

    def log_message(self, *a):
        pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="shortbook")
    ap.add_argument("cmd", choices=["run", "status", "report", "market", "leverage", "check",
                                    "live-check", "live-setup", "live-status", "live-stop", "live-resume", "live-close", "live-rehome", "live-transfer", "live-test",
                                    "vault-check", "vault-status"])
    ap.add_argument("base", nargs="?", default=None, help="live-close: the token, e.g. PREDICT")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--withdraw", type=float, default=0.0, help="live-transfer: USD taken out")
    ap.add_argument("--deposit", type=float, default=0.0, help="live-transfer: USD put back")
    ap.add_argument("--venue", default=None, help="live-transfer: which account")
    ap.add_argument("--test-usd", type=float, default=6.0, help="live-test: test short size")
    ap.add_argument("--note", default=None, help="live-transfer: free text")
    ap.add_argument("--book", default=None, help="an extra paper book from SB_EXTRA_BOOKS, e.g. r3 (its own db, never live)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = Config.from_env(book=a.book)
    if a.book and (a.cmd.startswith("live") or a.cmd.startswith("vault")):
        print("extra paper books have no live mirror")
        return 1
    if a.cmd == "check":
        for k, v in check(cfg).items():
            print(f"{k:16} {v}")
        return 0
    if a.cmd == "live-check":
        print(json.dumps(live_check(), indent=2, default=str))
        return 0
    if a.cmd == "vault-check":
        print(json.dumps(vault_check(cfg), indent=2, default=str))
        return 0
    if a.cmd == "vault-status":
        print(json.dumps(vaultmod.VaultSync(cfg, Store(cfg.db_path)).status(), indent=2, default=str))
        return 0
    if a.cmd == "live-setup":
        v = livemod.venues_from_env().get("bybit")
        if not v:
            print("no Bybit keys in env")
            return 1
        try:
            print(json.dumps({"set_margin_mode": v.set_isolated(), "account": v.account()}, indent=2, default=str))
        except Exception as e:
            print(f"failed: {e}")
            return 1
        return 0
    if a.cmd == "live-transfer":
        lb = livemod.LiveBook(cfg, Store(cfg.db_path), venues={})
        try:
            out = lb.transfer(a.withdraw, a.deposit, a.venue, a.note)
        except ValueError as e:
            print(e)
            return 1
        print(json.dumps({k: out[k] for k in ("halt", "nav_usd", "nav_real_usd", "nav_offset_usd")}, indent=2, default=str))
        return 0
    if a.cmd == "live-test":   # real ~$6 short + cover; prints the size the next real short would get
        lb = livemod.LiveBook(cfg, Store(cfg.db_path))
        try:
            out = lb.test_trade(a.venue or "bybit", a.base or "DOGEUSDT", a.test_usd)
        except Exception as e:
            print(f"failed: {e}")
            return 1
        print(json.dumps(out, indent=2, default=str))
        return 0 if not out.get("left_open_qty") else 2
    if a.cmd in ("live-status", "live-stop", "live-resume", "live-close", "live-rehome"):
        if a.cmd == "live-close" and not a.base:
            print("usage: python -m shortbook live-close BASE")
            return 1
        lb = livemod.LiveBook(cfg, Store(cfg.db_path), venues=livemod.venues_from_env())
        out = (lb.stop() if a.cmd == "live-stop" else lb.resume() if a.cmd == "live-resume"
               else lb.close(a.base) if a.cmd == "live-close" else lb.rehome() if a.cmd == "live-rehome" else lb.status())
        print(json.dumps(out, indent=2, default=str))
        return 0
    book = build(cfg)
    if a.cmd == "run":
        if cfg.health_port:
            serve(book, cfg.health_port)
        logging.info("shortbook paper book: NAV $%s, groups %s", f"{book.nav():,.0f}", cfg.groups)
        if book.vault:
            logging.warning("VAULT MODE ON (%s), vault %s", book.vault.mode.upper(), cfg.vault_address or "unset")
        if book.live:
            logging.warning("LIVE MIRROR ON (%s), venues %s", book.live.mode.upper(), book.live.venues and sorted(book.live.venues))
        book.run_forever()
        return 0
    if a.cmd == "leverage":
        out = leverage.profiles(book)
        if not a.json:
            print(leverage.render(out))
        else:
            print(json.dumps(out, indent=2, default=str))
        return 0
    if a.cmd == "market":
        while market.track(book, limit=200):   # fill whatever is missing first (the running book keeps doing this)
            pass
        out = market.analyse(book.s, cfg.fee_round_trip_pct)
        print(json.dumps(out, indent=2, default=str) if a.json else market.render(out))
        return 0
    out = status(book) if a.cmd == "status" else report(book)
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
