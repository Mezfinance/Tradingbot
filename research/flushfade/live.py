"""Live PAPER recorder for the dump-buy (flush fade long). Never trades. Measures what the backtest can't: the real
order book and fill price at the moment of each dump, against the 1-minute bar price the backtest assumes.

  python live.py run    --dir /tmp/ff --hours 168     # nohup it; appends events to DIR/live.jsonl
  python live.py report --dir /tmp/ff                 # any time

Signal = the backtest rule (flush.py): every minute the Bybit bulk ticker's last price is taken as that minute's
close (sampled <= --poll s after the minute turns); a flush DOWN is close / close 3 minutes earlier - 1 <= -D that
first crosses D (D in --moves, default 5 and 8 %; 5% is logged to measure the fill gap on more events, the backtest
edge was only at 8%), confirmed with 1m klines: the 3 completed minutes' turnover >= --vol x 3 x the median minute
turnover of the 60 minutes before. Universe = Bybit USDT perps with 24h turnover >= --min-turn (refreshed hourly).

At the signal (the minute right after the crossing close, i.e. the backtest's entry minute): Bybit order book
(200 levels) -> paper BUY VWAP walking the asks for $2k / $10k / $30k, spread, depth within 0.5%; then (in the
background) every venue's book via multi.py (true depth in a dump). At entry + 5/15/30/60 min: Bybit book -> paper
SELL VWAP walking the bids for the same sizes. After the last exit: 1m klines -> the backtest's prices (open of the
entry minute, open at entry + H) for the same event. Net = sell / buy - 1 - 2 x taker fee (0.055%).

Report: per threshold and hold: events, live net per size, bar net (backtest pricing, same fees + half spread),
fill gap = live buy VWAP vs bar open (bps, + = live worse) and live sell vs bar exit, depth at the dump vs the
quiet-time snapshot (xbooks.json / books.json), the list of events.
Caveat: the recorder samples every --poll seconds over REST, so its own detection lags a real bot by 0-2 s plus a
request; real fills would also queue behind faster bots. It is still a far better read than 1m bars.
"""
import argparse
import json
import os
import statistics as stt
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flush  # noqa: E402

M = 60
SIZES = (2000, 10000, 30000)
HOLDS = (5, 15, 30, 60)
FEE = 0.00055
LOCK = threading.Lock()
_V, _V_t = None, 0.0


def walk(levels, usd):
    """levels [(price, qty)] best first -> (VWAP, filled $). Fills up to the book's end."""
    got = cost = 0.0
    for p, q in levels:
        take = min(p * q, usd - got)
        if take <= 0:
            break
        cost += take / p  # qty
        got += take
    return (got / cost if cost else None), got


def book(sym):
    r = flush.get("orderbook", {"category": "linear", "symbol": sym, "limit": 200})
    if not r or not r.get("b") or not r.get("a"):
        return None
    b = [(float(p), float(q)) for p, q in r["b"]]
    a = [(float(p), float(q)) for p, q in r["a"]]
    mid = (b[0][0] + a[0][0]) / 2
    return {"t": time.time(), "bid": b[0][0], "ask": a[0][0], "mid": mid,
            "d_bid": sum(p * q for p, q in b if p >= mid * 0.995), "d_ask": sum(p * q for p, q in a if p <= mid * 1.005),
            "b": b, "a": a}


def vol_ratio(sym, k, t_cross):
    """Turnover of the k completed minutes ending at t_cross (minute start of the crossing close) vs k x median of
    the 60 minutes before; from 1m klines."""
    r = flush.get("kline", {"category": "linear", "symbol": sym, "interval": "1", "limit": 80})
    rows = sorted(((int(x[0]) // 1000, float(x[6])) for x in (r or {}).get("list") or []))
    tv = {t: v for t, v in rows}
    win = [tv.get(t_cross - i * M) for i in range(k)]
    base = [tv.get(t_cross - (k + i) * M) for i in range(M)]
    if any(x is None for x in win) or sum(1 for x in base if x is not None) < 40:
        return None
    med = sorted(x for x in base if x is not None)
    med = med[len(med) // 2]
    return sum(win) / (k * med) if med > 0 else 99.0


def emit(path, rec):
    with LOCK:
        with open(path, "a") as f:
            f.write(json.dumps(rec) + "\n")


def handle_event(a, ev, path):
    """Runs in a thread: entry book, venue books, exits, then bar prices."""
    sym = ev["sym"]
    bk = book(sym)
    if not bk:
        ev["err"] = "no book at entry"
        emit(path, {"type": "event", **ev})
        return
    ev["entry"] = {"t": bk["t"], "bid": bk["bid"], "ask": bk["ask"], "d_bid": bk["d_bid"], "d_ask": bk["d_ask"],
                   "buy": {str(s): walk(bk["a"], s) for s in SIZES}}
    emit(path, {"type": "entry", **ev})
    if a.venues:
        try:
            import multi
            with LOCK:  # one Venues setup per hour, shared by all event threads
                global _V, _V_t
                if _V is None or time.time() - _V_t > 3600:
                    _V = multi.Venues()
                    _V.setup()
                    _V_t = time.time()
            out, _ = multi.snap_coin(_V, {"symbol": sym}, bk["mid"])
            emit(path, {"type": "venues", "id": ev["id"], "books": out})
        except Exception as e:  # never let the venue read kill the event
            emit(path, {"type": "venues", "id": ev["id"], "err": str(e)[:200]})
    t0 = ev["t_entry_min"]
    exits = {}
    for h in HOLDS:
        w = t0 + h * M - time.time()
        if w > 0:
            time.sleep(w)
        bx = book(sym)
        if bx:
            exits[str(h)] = {"t": bx["t"], "bid": bx["bid"], "ask": bx["ask"],
                             "sell": {str(s): walk(bx["b"], s) for s in SIZES}}
    time.sleep(90)
    r = flush.get("kline", {"category": "linear", "symbol": sym, "interval": "1", "start": (t0 - 5 * M) * 1000,
                            "end": (t0 + 62 * M) * 1000, "limit": 200})
    opens = {int(x[0]) // 1000: float(x[1]) for x in (r or {}).get("list") or []}
    bars = {"entry_open": opens.get(t0), "exit_open": {str(h): opens.get(t0 + h * M) for h in HOLDS}}
    emit(path, {"type": "done", "id": ev["id"], "sym": sym, "exits": exits, "bars": bars})


def cmd_run(a):
    flush.RATE.gap = 1.0 / a.rps
    path = os.path.join(a.dir, "live.jsonl")
    Ds = sorted(float(x) / 100 for x in a.moves.split(","))
    t_end = time.time() + a.hours * 3600
    closes, prev_r, uni, uni_t = {}, {}, set(), 0
    last_min = None
    print(f"live recorder: moves {a.moves}% over {a.k} min, vol >= {a.vol}x, poll {a.poll}s, venues {bool(a.venues)}, "
          f"until {time.strftime('%Y-%m-%d %H:%M', time.gmtime(t_end))} UTC -> {path}", flush=True)
    n_ev = 0
    while time.time() < t_end:
        t = time.time()
        if t - uni_t > 3600:
            uni = {r["symbol"] for r in flush.universe(a.min_turn) if r["symbol"] != "BTCUSDT"}
            uni_t = t
            print(f"{time.strftime('%H:%M:%S')} universe {len(uni)}", flush=True)
        cur = int(t) // M * M
        if cur != last_min:
            tk = flush.get("tickers", {"category": "linear"}) or {}
            t_close = cur - M  # minute that just ended
            for x in tk.get("list") or []:
                s = x.get("symbol")
                if s not in uni:
                    continue
                px = float(x.get("lastPrice") or 0)
                if px <= 0:
                    continue
                h = closes.setdefault(s, {})
                h[t_close] = px
                for old in [k for k in h if k < t_close - 10 * M]:
                    del h[old]
                base = h.get(t_close - a.k * M)
                if not base:
                    continue
                r = px / base - 1
                pr = prev_r.get(s, 0.0)
                prev_r[s] = r
                xs = [D for D in Ds if r <= -D and pr > -D]
                if not xs:
                    continue
                vr = vol_ratio(s, a.k, t_close - (a.k - 1) * M)
                if vr is None or vr < a.vol:
                    emit(path, {"type": "skip", "sym": s, "t": t_close, "r": r, "vr": vr})
                    continue
                n_ev += 1
                ev = {"id": f"{s}-{t_close}", "sym": s, "t_signal": time.time(), "t_cross_min": t_close,
                      "t_entry_min": cur, "r": r, "vr": vr, "xs": [D * 100 for D in xs], "detect_lag_s": time.time() - cur}
                print(f"{time.strftime('%H:%M:%S')} EVENT {s} {r*100:+.1f}% vol {vr:.1f}x thresholds {ev['xs']}",
                      flush=True)
                threading.Thread(target=handle_event, args=(a, ev, path), daemon=True).start()
            last_min = cur
            if cur % 3600 == 0:
                print(f"{time.strftime('%H:%M:%S')} alive, {n_ev} events so far, {threading.active_count() - 1} open",
                      flush=True)
        time.sleep(a.poll)
    print("live recorder done (open events finish in the background for up to 62 min)", flush=True)
    while threading.active_count() > 1:
        time.sleep(30)
    return 0


def load(path):
    ev = {}
    for line in open(path):
        r = json.loads(line)
        if r["type"] == "entry":
            ev[r["id"]] = r
        elif r["type"] == "done" and r["id"] in ev:
            ev[r["id"]].update(exits=r["exits"], bars=r["bars"])
        elif r["type"] == "venues" and r["id"] in ev:
            ev[r["id"]]["venues"] = r.get("books")
    return list(ev.values())


def cmd_report(a):
    path = os.path.join(a.dir, "live.jsonl")
    evs = load(path)
    done = [e for e in evs if e.get("exits")]
    print(f"LIVE PAPER RECORDER: {len(evs)} events ({len(done)} with exits) in {path}")
    if not done:
        return 0
    t0, t1 = min(e["t_signal"] for e in evs), max(e["t_signal"] for e in evs)
    print(f"  {time.strftime('%m-%d %H:%M', time.gmtime(t0))} .. {time.strftime('%m-%d %H:%M', time.gmtime(t1))} UTC, "
          f"median detect lag {stt.median(e['detect_lag_s'] for e in evs):.1f}s after the minute turned\n")
    for D in sorted({d for e in done for d in e["xs"]}):
        sub = [e for e in done if any(abs(x - D) < 1e-9 for x in e["xs"])]
        print(f"=== flush >= {D:g}%: {len(sub)} events ===")
        gaps = [(e["entry"]["buy"]["2000"][0] / e["bars"]["entry_open"] - 1) * 1e4 for e in sub
                if e["bars"].get("entry_open") and e["entry"]["buy"]["2000"][0]]
        if gaps:
            print(f"  entry fill gap ($2k buy VWAP vs bar open): median {stt.median(gaps):+.0f} bps, mean {stt.mean(gaps):+.0f}")
        print(f"  {'hold':>4} {'n':>3}  {'bar net':>8}  " + "  ".join(f"{'live $'+str(s//1000)+'k':>9}" for s in SIZES)
              + "  exit gap")
        for h in HOLDS:
            hs = str(h)
            rows = [e for e in sub if hs in e["exits"] and e["bars"]["exit_open"].get(hs) and e["bars"].get("entry_open")]
            if not rows:
                continue
            bar = [e["bars"]["exit_open"][hs] / e["bars"]["entry_open"] - 1 - 2 * FEE
                   - (e["entry"]["ask"] - e["entry"]["bid"]) / e["entry"]["ask"] for e in rows]
            live = {}
            for s in SIZES:
                v = []
                for e in rows:
                    bp, bf = e["entry"]["buy"][str(s)]
                    sp, sf = e["exits"][hs]["sell"][str(s)]
                    if bp and sp and bf >= 0.99 * s and sf >= 0.99 * s:
                        v.append(sp / bp - 1 - 2 * FEE)
                live[s] = v
            xg = [(e["exits"][hs]["sell"]["2000"][0] / e["bars"]["exit_open"][hs] - 1) * 1e4 for e in rows
                  if e["exits"][hs]["sell"]["2000"][0]]
            print(f"  {h:>3}m {len(rows):>3}  {stt.mean(bar)*100:+7.2f}%  "
                  + "  ".join(f"{stt.mean(live[s])*100:+7.2f}%{'' if len(live[s]) == len(rows) else '*'}" if live[s]
                              else f"{'-':>9}" for s in SIZES)
                  + (f"  {stt.median(xg):+.0f} bps" if xg else ""))
        print("  (* = some events lacked book depth for that size within 200 levels; those are left out)\n")
    print("EVENTS (newest last): time, coin, flush, vol x, Bybit depth ask/bid at the dump, $10k buy slip vs mid, live net 15m @ $10k")
    for e in sorted(done, key=lambda e: e["t_signal"])[-40:]:
        bp = e["entry"]["buy"]["10000"][0]
        mid = (e["entry"]["bid"] + e["entry"]["ask"]) / 2
        sp = e["exits"].get("15", {}).get("sell", {}).get("10000", [None])[0]
        net = f"{(sp / bp - 1 - 2 * FEE) * 100:+6.2f}%" if bp and sp else "   -  "
        nv = len(e.get("venues") or {})
        print(f"  {time.strftime('%m-%d %H:%M', time.gmtime(e['t_signal']))} {e['sym']:<16} {e['r']*100:+6.1f}% "
              f"{e['vr']:5.1f}x  ${e['entry']['d_ask']:>9,.0f} / ${e['entry']['d_bid']:>9,.0f}  "
              f"{((bp / mid - 1) * 1e4 if bp else 0):+5.0f} bps  {net}  venues {nv}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("run")
    p.add_argument("--dir", default="/tmp/ff")
    p.add_argument("--hours", type=float, default=168)
    p.add_argument("--moves", default="5,8")
    p.add_argument("--k", type=int, default=3)
    p.add_argument("--vol", type=float, default=3)
    p.add_argument("--poll", type=float, default=2)
    p.add_argument("--rps", type=float, default=4)
    p.add_argument("--min-turn", type=float, default=2e6)
    p.add_argument("--venues", type=int, default=1)
    p = sp.add_parser("report")
    p.add_argument("--dir", default="/tmp/ff")
    a = ap.parse_args(argv)
    return {"run": cmd_run, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
