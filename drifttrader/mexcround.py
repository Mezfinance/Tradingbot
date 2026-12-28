"""12-28 Jerome: one REAL tiny MEXC round trip through the live book's own path before trading live.

Uses trader.MexcExec with the same fundlive Feed the live book uses: SHORT ~$6 at 1x isolated with the 8% stop attached
to the opening market order (stop_px, fair-price trigger), waits --hold s, shows the position and MEXC's stop orders,
closes it reduce-only (hedge side 2 / one-way reduceOnly) with the feed's book, then shows both fills, fees, whether
the position is gone and whether the stop order went with it. Never touches a coin that already has a position.
Dry (plan only) unless DRIFT_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK is on the command.
  python3 mexcround.py [--symbol DOGE_USDT] [--usd 6] [--hold 20]
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import trader as tr  # noqa: E402

CANDIDATES = ["DOGE_USDT", "XRP_USDT", "TRX_USDT", "ADA_USDT", "SOL_USDT"]
MAX_USD = 15.0


def stops(ex, sym):
    out = {}
    for path in ("/api/v1/private/stoporder/open_orders", "/api/v1/private/stoporder/list/orders",
                 "/api/v1/private/planorder/list/orders"):
        try:
            out[path.rsplit("/private/", 1)[1]] = ex._get(path, {"symbol": sym, "page_num": 1, "page_size": 20})
        except Exception as e:  # noqa: BLE001
            out[path.rsplit("/private/", 1)[1]] = f"error {e}"[:200]
    return out


def positions(ex, sym):
    try:
        return [r for r in ex._get("/api/v1/private/position/open_positions", {"symbol": sym}) or []
                if r.get("symbol") == sym]
    except Exception as e:  # noqa: BLE001
        return f"error {e}"[:200]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default=None)
    ap.add_argument("--usd", type=float, default=6.0)
    ap.add_argument("--hold", type=float, default=20.0)
    a = ap.parse_args()
    tr.force_ipv4()
    key, sec = os.environ.get("MEXC_DRIFT_KEY", ""), os.environ.get("MEXC_DRIFT_SECRET", "")
    if not key or not sec:
        print("MEXC_DRIFT_KEY / MEXC_DRIFT_SECRET not set")
        return
    real = os.environ.get("DRIFT_LIVE_CONFIRM") == tr.LIVE_CONFIRM
    feed = tr.fundlive.Feed()
    feed.setup()
    ex = tr.MexcExec(key, sec, feed, 1)
    pick = None
    for sym in ([a.symbol] if a.symbol else CANDIDATES):
        try:
            cs, mn, vu, pu, api, fee = ex.spec(sym)
        except Exception as e:  # noqa: BLE001
            print(f"{sym}: {e}")
            continue
        bk = ex.book(sym)
        m = tr.mid_of(bk) if bk else 0
        if m <= 0 or api is False:
            print(f"{sym}: no book or not open to API")
            continue
        need = mn * cs * m * 1.01
        usd = max(a.usd, need)
        if usd > MAX_USD:
            print(f"{sym}: minimum order ${need:.2f} > ${MAX_USD:.0f}")
            continue
        if abs(ex.position(sym)) > 0:
            print(f"{sym}: position already open, skipped")
            continue
        pick = (sym, usd, m, cs, fee)
        break
    if not pick:
        print("no coin fits; pass --symbol")
        return
    sym, usd, m, cs, fee = pick
    stop = tr.stop_px(m, -1, 8.0)
    print(f"plan: SHORT ~${usd:.2f} {sym} at 1x isolated, mid {m}, stop {stop} (+8%), hold {a.hold:g} s, "
          f"published taker {fee}; position mode {ex.pos_mode()} (1 hedge, 2 one-way); "
          f"equity ${ex.equity():.2f} available ${ex.available():.2f}")
    if not real:
        print("DRY: plan only. Add DRIFT_LIVE_CONFIRM on the command to place the orders.")
        return
    o = ex.market(sym, -1, usd, bk=ex.book(sym), stop=stop)
    print(f"OPEN  {json.dumps(o)}  fee rate {o['fee'] / (o['px'] * o['qty']) if o.get('px') and o.get('qty') else None}")
    time.sleep(2)
    print(f"position after open: {json.dumps(positions(ex, sym))}")
    print(f"stop orders after open: {json.dumps(stops(ex, sym))}")
    time.sleep(max(0.0, a.hold - 2))
    try:
        c = ex.market(sym, 1, 0, bk=ex.book(sym), qty=o["qty"], reduce=True)
        print(f"CLOSE {json.dumps(c)}  fee rate {c['fee'] / (c['px'] * c['qty']) if c.get('px') and c.get('qty') else None}")
        print(f"round trip pnl {-(c['px'] - o['px']) * o['qty'] - o['fee'] - c['fee']:+.6f} USDT")
    except Exception as e:  # noqa: BLE001
        print(f"CLOSE FAILED: {e}  -> close {sym} by hand on MEXC")
    time.sleep(2)
    left = positions(ex, sym)
    print(f"position after close: {json.dumps(left)}  -> {'GONE' if left == [] else 'STILL OPEN / unknown'}")
    print(f"stop orders after close: {json.dumps(stops(ex, sym))}")


if __name__ == "__main__":
    main()
