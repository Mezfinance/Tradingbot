"""Live leverage profiles for MZF Short Only: what the book would have made at 1x, 2x, 3x, 4x ... on the same shorts.

The book itself trades at 1x (each short up to `trade_pct` of NAV, open shorts <= `gross_cap_pct` of NAV). A profile at
leverage L takes every short the book opened and scales it, from the same entry and exit prices and funding:
- notional = min(L x size, max(size, the short's open-interest cap)): a short that was already at the 2%-of-OI cap
  can't grow, one held back by the cap or by gross room grows up to L times;
- costs = notional x (round trip + 2 x impact_k x sqrt(notional / 24h volume)); funding scales with notional;
- isolated margin = notional / L; liquidated once the highest price seen since entry (`positions.max_px`, read every
  manage pass, so spikes between passes are missed) is 1/L - MM above the entry: the loss is the margin plus
  LIQ_FEE of notional, and the short stops counting for that profile.
Stop variants (`stop_profiles`, e.g. "25", 12-07): the same profile with a cover once the highest price seen is
that % above entry (only where the stop sits below the liquidation level): loss = stop x notional + costs, funding
to date kept. Stored in `lev_equity_s` (ts, lev, stop). View only: the book's own exits don't change.
Profits are not reinvested: each profile = starting cash + the sum of its shorts' results. NAV per profile is
stored hourly in `lev_equity` (from `Book.snapshot`), which gives drawdown and a Sharpe ratio."""
from __future__ import annotations
import json, math, statistics

MM = 0.025
LIQ_FEE = 0.01
DEFAULT_IMPACT = 0.005
MAX_IMPACT = 0.05


def ensure(store) -> None:
    cols = {r["name"] for r in store.q("PRAGMA table_info(positions)")}
    if "max_px" not in cols:
        store.x("ALTER TABLE positions ADD COLUMN max_px REAL")
    store.x("CREATE TABLE IF NOT EXISTS lev_equity (ts REAL, lev REAL, nav REAL, open_usd REAL, PRIMARY KEY (ts, lev))")
    store.x("CREATE TABLE IF NOT EXISTS lev_equity_s (ts REAL, lev REAL, stop REAL, nav REAL, open_usd REAL,"
            " PRIMARY KEY (ts, lev, stop))")


def levels(cfg) -> list[float]:
    out = []
    for x in str(cfg.leverage_profiles).split(","):
        try:
            v = float(x)
        except ValueError:
            continue
        if v > 0:
            out.append(v)
    return sorted(set(out))


def stops(cfg) -> list[float]:
    """Stop variants as fractions (0 = no stop, always first)."""
    out = [0.0]
    for x in str(getattr(cfg, "stop_profiles", "") or "").split(","):
        try:
            v = float(x) / 100
        except ValueError:
            continue
        if v > 0 and v not in out:
            out.append(v)
    return out


def combos(cfg) -> list[tuple[float, float]]:
    return [(L, st) for st in stops(cfg) for L in levels(cfg) if st == 0 or st < 1 / L - MM]


def position(p, L: float, cfg, stop: float = 0.0) -> dict:
    """One short at leverage L: notional, P&L now (open) or final (closed), liquidated or not."""
    data = json.loads(p["data"] or "{}")
    size, entry = p["size_usd"], p["entry_px"]
    cap = data.get("oi_cap_usd") or size
    notional = min(L * size, max(size, cap))
    vol = ((data.get("perps") or {}).get(p["venue"]) or {}).get("vol24_usd")
    impact = min(MAX_IMPACT, cfg.impact_k * math.sqrt(notional / vol)) if vol else DEFAULT_IMPACT
    fees = notional * (cfg.fee_round_trip_pct / 100 + 2 * impact)
    hi = max(x for x in (p["max_px"], p["last_px"], p["exit_px"], entry) if x)
    stopped = bool(stop) and stop < 1 / L - MM and hi / entry - 1 >= stop   # the price passes the stop first
    liquidated = not stopped and hi / entry - 1 >= 1 / L - MM
    funding_now = (p["funding_usd"] or 0) * notional / size if size else 0
    if liquidated:
        pnl = -notional / L - LIQ_FEE * notional
    elif stopped:
        pnl = -notional * stop + funding_now - fees
    else:
        px = p["exit_px"] if p["status"] == "closed" else p["last_px"]
        funding = (p["funding_usd"] or 0) * notional / size if size else 0
        pnl = notional * (entry - px) / entry + funding - fees
    return {"notional": notional, "pnl": pnl, "liquidated": liquidated, "stopped": stopped,
            "open": p["status"] == "open" and not liquidated and not stopped, "ret": pnl / (notional / L) if notional else 0}


def navs(book) -> dict:
    """Keyed by L for the no-stop profiles (as before) and by (L, stop) for stop variants."""
    ensure(book.s)
    rows = book.s.q("SELECT * FROM positions")
    out = {}
    for L, st in combos(book.cfg):
        ps = [position(p, L, book.cfg, st) for p in rows]
        out[L if not st else (L, st)] = {"nav": book.cfg.cash_usd + sum(x["pnl"] for x in ps),
                                         "open_usd": sum(x["notional"] for x in ps if x["open"]),
                                         "liquidated": sum(x["liquidated"] for x in ps),
                                         "stopped": sum(x["stopped"] for x in ps), "positions": ps}
    return out


def snapshot(book, ts: float) -> None:
    for k, v in navs(book).items():
        if isinstance(k, tuple):
            book.s.x("INSERT OR REPLACE INTO lev_equity_s (ts, lev, stop, nav, open_usd) VALUES (?, ?, ?, ?, ?)",
                     (ts, k[0], k[1], v["nav"], v["open_usd"]))
        else:
            book.s.x("INSERT OR REPLACE INTO lev_equity (ts, lev, nav, open_usd) VALUES (?, ?, ?, ?)", (ts, k, v["nav"], v["open_usd"]))


def track_high(book, p, price: float) -> None:
    if price and (p["max_px"] is None or price > p["max_px"]):
        book.s.x("UPDATE positions SET max_px=? WHERE id=?", (price, p["id"]))


def _curve_stats(points: list[tuple[float, float]], start: float) -> dict:
    if not points:
        return {"max_drawdown_pct": 0.0, "sharpe": None, "vol_pct": None}
    peak, dd = start, 0.0
    for _, v in points:
        peak = max(peak, v); dd = min(dd, v / peak - 1 if peak else 0)
    daily, last_day = [], None
    for ts, v in points:              # last value of each UTC day
        d = int(ts // 86400)
        if d != last_day:
            daily.append(v); last_day = d
        else:
            daily[-1] = v
    rets = [b / a - 1 for a, b in zip(daily, daily[1:]) if a > 0]
    sharpe = vol = None
    if len(rets) >= 5:
        sd = statistics.pstdev(rets)
        vol = sd * math.sqrt(365) * 100
        sharpe = (statistics.mean(rets) * 365) / (sd * math.sqrt(365)) if sd else None
    return {"max_drawdown_pct": round(dd * 100, 2), "sharpe": round(sharpe, 2) if sharpe is not None else None,
            "vol_pct": round(vol, 1) if vol is not None else None}


EQUITY_POINTS = 500


def profiles(book) -> dict:
    """Per leverage: NAV, return, drawdown, Sharpe (daily, needs 5+ days), liquidations, trades, mean and win of
    closed shorts on their margin, gross exposure, and the hourly curve."""
    ensure(book.s)
    start = book.cfg.cash_usd
    cur = navs(book)
    out = []
    for k, v in cur.items():
        L, st = k if isinstance(k, tuple) else (k, 0.0)
        if st:
            pts = [(r["ts"], r["nav"]) for r in book.s.q("SELECT ts, nav FROM lev_equity_s WHERE lev=? AND stop=? ORDER BY ts", (L, st))]
        else:
            pts = [(r["ts"], r["nav"]) for r in book.s.q("SELECT ts, nav FROM lev_equity WHERE lev=? ORDER BY ts", (L,))]
        closed = [x for x in v["positions"] if not x["open"]]
        rets = [x["ret"] for x in closed]
        step = max(1, len(pts) // EQUITY_POINTS)
        curve = [[t, round(n, 2)] for t, n in pts[::step]]
        out.append({"lev": L, "stop_pct": round(st * 100, 2), "stopped": v["stopped"],
                    "label": f"{L:g}x" + (f" stop +{st * 100:g}%" if st else ""), "nav_usd": round(v["nav"], 2), "return_pct": round((v["nav"] / start - 1) * 100, 3),
                    "pnl_usd": round(v["nav"] - start, 2), "open_usd": round(v["open_usd"], 2),
                    "gross_x": round(v["open_usd"] / v["nav"], 3) if v["nav"] > 0 else None,
                    "shorts": len(v["positions"]), "closed": len(closed), "liquidated": v["liquidated"],
                    "mean_on_margin_pct": round(100 * sum(rets) / len(rets), 2) if rets else None,
                    "win_pct": round(100 * sum(r > 0 for r in rets) / len(rets)) if rets else None,
                    **_curve_stats(pts, start), "equity": curve})
    bt = BOOK_BACKTEST.get(getattr(book.cfg, "book", "") or "", {})
    return {"start_usd": start, "mm_pct": MM * 100, "liq_fee_pct": LIQ_FEE * 100, "profiles": out,
            "backtest": bt.get("backtest", BACKTEST), "backtest_cols": bt.get("cols", BACKTEST_COLS),
            "backtest_note": bt.get("note", BACKTEST_NOTE)}


# research/listings/s1_leverage_results.txt, $1M, sized on starting capital, isolated margin, half edge (the planning
# case): Sharpe / max drawdown / 1-year median / chance of a 30%+ drawdown in a year / chance NAV falls below half
BACKTEST = {"1": [1.27, -27, 43, 6, 0], "1.5": [1.43, -32, 64, 17, 0], "2": [1.60, -26, 95, 18, 1],
            "3": [1.50, -26, 95, 47, 3], "4": [1.40, -40, 107, 54, 6]}
BACKTEST_COLS = [["Backtest Sharpe", ""], ["DD", "%"], ["1y median", "+%"], ["P(DD>30%)", "%"]]
BACKTEST_NOTE = "Backtest column: half the historical edge, $1M."
# 12-07 R3 (research/listings/s1_capacity.py, step 16): R3 set, 2024H2-2026H2 (~2.2 y), shorts on Bybit only (depth
# m 0.3), $100k fixed size (10% margin per trade), notional <= 2% of Binance OI x m, sqrt impact, liquidation on close
# + 5% wick, full edge. Yearly return / max drawdown; Sharpe and 3x/4x were not run for R3.
BOOK_BACKTEST = {"r3": {"backtest": {"1": [149, -29], "2": [315, -60]},
                        "cols": [["Backtest return/yr", "+%"], ["Max DD", "%"]],
                        "note": "Backtest columns: R3 set 2024-26, Bybit-only depth, $100k fixed 10% margin, full edge "
                                "(s1_capacity, 12-07); 3x/4x not run."}}


def render(out: dict) -> str:
    lines = [f"LEVERAGE PROFILES (same shorts as the 1x book, isolated margin, liquidated at 1/L - {out['mm_pct']:.1f}%"
             f" above entry, profits not reinvested; start ${out['start_usd']:,.0f})",
             f"{'profile':>12} {'NAV $':>12} {'return':>8} {'max DD':>7} {'Sharpe':>6} {'shorts':>6} {'closed':>6} {'liq':>4} "
             f"{'mean on margin':>14} {'win':>5} {'gross':>6}   backtest half edge: Sharpe / DD / 1y median / P(DD>30%)"]
    for p in out["profiles"]:
        b = None if p.get("stop_pct") else out["backtest"].get(f"{p['lev']:g}")
        f = lambda x, s="": "-" if x is None else f"{x:+.1f}{s}"
        lines.append(f"{p.get('label', p['lev']):>12} {p['nav_usd']:>12,.0f} {p['return_pct']:>+7.2f}% {p['max_drawdown_pct']:>6.1f}% "
                     f"{('-' if p['sharpe'] is None else format(p['sharpe'], '.2f')):>6} {p['shorts']:>6} {p['closed']:>6} "
                     f"{p['liquidated']:>4} {f(p['mean_on_margin_pct'], '%'):>14} {('-' if p['win_pct'] is None else str(p['win_pct']) + '%'):>5} "
                     f"{('-' if p['gross_x'] is None else format(p['gross_x'], '.2f') + 'x'):>6}"
                     + (f"   {b[0]:.2f} / {b[1]}% / +{b[2]}% / {b[3]}%" if b else ""))
    lines.append("Sharpe needs 5+ days of hourly NAV. Judge after 30+ closed shorts.")
    return "\n".join(lines)
