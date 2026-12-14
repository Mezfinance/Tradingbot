"""Realistic return by starting NAV with capacity limits (12-07, Jerome: 'what's the real possible return with OI and
everything else taken into account'). Same trades and sets as s1_sizing.py (live four, R2, R3; Bybit/Gate-shortable,
deduped), replayed hourly as one book with the paper book's own rules (shortbook/book.py, leverage.py):
  notional = min(10% x NAV x lev, 2% x OI x m); margin = notional / lev; open margin <= NAV
  OI = the event's Binance USD-M open interest, median of the first 48 h (venue_capacity.py; group 25th percentile when
       Binance had none, flagged oi_est). m = venue depth vs Binance at entry (oi_spread.py 12-05: Bybit+Gate / Binance
       median ~0.5 on the paper book's entries, Bybit alone ~0.3):
       m 0.3 = Bybit only (live today), 0.5 = spread over Bybit + Gate, 1.5 = Binance + Bybit + Gate (Panama entity)
  impact per side = min(5%, 0.10 x sqrt(notional / (24h Binance perp volume x m))); 0.2% fees; 7-day funding
  isolated: liquidated when the hourly close x (1 + WICK) reaches 1/lev - 2.5% (whole margin + entry impact lost);
  stop +25%: covered when the close x (1 + WICK) reaches +25%, filled at max(stop, close) + exit impact.
  WICK = 5% allowance for intrahour highs (paths are hourly closes only).
  compounding: size from current NAV; fixed: size from the starting NAV, profits not reinvested.
Prints per set / venue depth / mode: start NAV $1k..$10M -> yearly profit ($ and %), max DD, worst month, share of
trades capped by OI, median impact. Also lists A Binance trades in R3 to check no tokenized stock/ETF 'B' listings.
Read-only on s1x: cd /tmp/s1x && python -u scripts/s1_capacity.py (needs scripts/s1_sizing.py for the sets)."""
import json, sys, time, collections, math, os
import numpy as np
from s1_sizing import sets, base, month
H = 3600
W, CAP_OI, MMR, K_IMP, MAX_IMP, FEE, WICK, STOP = 0.10, 0.02, 0.025, 0.10, 0.05, 0.002, 0.05, 0.25
NAVS = tuple(float(x) for x in os.environ.get("CAP_NAVS", "1e3,1e4,1e5,1e6,1e7").split(","))
QUICK = os.environ.get("CAP_QUICK") == "1"  # 12-07: R3 only, 1x isolated, fixed size (where does the cap bite)
DEPTH = {0.3: "Bybit only (live today)", 0.5: "Bybit + Gate", 1.5: "Binance + Bybit + Gate"}
MODES = (("1x isolated", 1, None), ("1x stop +25%", 1, STOP), ("2x isolated", 2, None), ("2x stop +25%", 2, STOP))

def prep(trades):
    P = []
    for t in trades:
        d = {int(h): r for h, r in t["path"]}; last, full = 0.0, []
        for h in range(169):
            last = d.get(h, last); full.append(last)
        P.append(full)
    return P

def replay(trades, paths, nav0, lev, stop, m, compound):
    liq_at = 1.0 / lev - MMR
    ev = collections.defaultdict(list)
    for i, t in enumerate(trades): ev[int(t["ts"]) // H].append(i)
    start, end = min(ev), max(ev) + 170
    cash, open_, navs, months = nav0, {}, [], {}
    capped = n = liq = stops = skipped = 0; imps = []; peak_m = 0.0; liq_ids = []
    for hr in range(start, end):
        unreal = 0.0
        for i in list(open_):
            notional, h0, imp = open_[i]; h = hr - h0
            r = paths[i][min(h, 168)]; rh = (1 + r) * (1 + WICK) - 1
            f = (trades[i].get("funding") or 0.0) * min(h, 168) / 168
            pnl = None
            if rh >= liq_at and not (stop is not None and stop < liq_at):
                pnl = notional * (-1.0 / lev - imp - FEE / 2); liq += 1; liq_ids.append(i)
            elif stop is not None and rh >= stop:
                pnl = notional * (-max(stop, r) + f - 2 * imp - FEE); stops += 1
            elif h >= 168:
                pnl = notional * (-r + f - 2 * imp - FEE)
            if pnl is not None:
                cash += pnl; del open_[i]; continue
            unreal += notional * (-r + f)
        nav = cash + unreal
        for i in ev.get(hr, []):
            t = trades[i]
            if nav <= 0: break
            want = W * lev * (nav if compound else nav0)
            cap = CAP_OI * (t.get("oi") or 0) * m
            room = (nav - sum(x[0] for x in open_.values()) / lev) * lev
            notional = min(want, cap, room)
            if notional < 5: skipped += 1; continue  # exchange minimum order / no room left
            capped += cap < want; n += 1
            vol = (t.get("vol24") or 0) * m
            imp = min(MAX_IMP, K_IMP * math.sqrt(notional / vol)) if vol > 0 else 0.005
            imps.append(imp); open_[i] = (notional, hr, imp)
        if nav > 0: peak_m = max(peak_m, sum(x[0] for x in open_.values()) / lev / nav)
        navs.append(nav); months[month(hr * H)] = nav
        if nav <= 0: break
    a = np.array(navs); dd = float(np.min(a / np.maximum.accumulate(a) - 1))
    yrs = len(a) / (24 * 365.25); fin = float(a[-1])
    cagr = (fin / nav0) ** (1 / yrs) - 1 if fin > 0 else -1.0
    mv = list(months.values()); mret = [mv[0] / nav0 - 1] + [b / x - 1 for x, b in zip(mv, mv[1:]) if x > 0]
    return dict(n=n, capped=capped, fin=fin, yrs=yrs, cagr=cagr, dd=dd, wm=min(mret), liq=liq, stops=stops, skipped=skipped, peak_margin=peak_m, liq_ids=liq_ids,
                imp=float(np.median(imps)) if imps else 0.0, yr_usd=(fin - nav0) / yrs, months=months, navs=navs)

def money(x):
    s = "-" if x < 0 else ""; x = abs(x)
    for d, u in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if x >= d: return f"{s}${x / d:.1f}{u}"
    return f"{s}${x:.0f}"

def table(name, tr, depths):
    P = prep(tr)
    est = sum(1 for t in tr if t.get("oi_est") or not t.get("oi"))
    print(f"\n=== {name}: {len(tr)} trades, {est} with estimated OI (group 25th pct), median OI "
          f"{money(float(np.median([t.get('oi') or 0 for t in tr])))}, median 24h vol {money(float(np.median([t.get('vol24') or 0 for t in tr])))} ===", flush=True)
    for m in depths:
        for compound in ((False,) if QUICK else (False, True)):
            print(f"\n  venue depth m={m} ({DEPTH[m]}), {'compounding' if compound else 'fixed size, profits not reinvested'}")
            print(f"    {'mode':13} {'start':>6} {'trades':>6} {'OI-capped':>9} {'impact':>6} {'end NAV':>9} {'per year':>9} {'%/yr':>8} {'max DD':>7} {'worst mo':>8} {'liq':>4} {'stop':>4}")
            for label, lev, stop in (MODES[:1] if QUICK else MODES):
                for nav0 in NAVS:
                    r = replay(tr, P, nav0, lev, stop, m, compound)
                    pct = r["cagr"] if compound else r["yr_usd"] / nav0
                    print(f"    {label:13} {money(nav0):>6} {r['n']:6d} {r['capped'] / max(r['n'], 1) * 100:8.0f}% {r['imp'] * 100:5.2f}% "
                          f"{money(r['fin']):>9} {money(r['yr_usd']):>9} {pct * 100:+7.0f}% {r['dd'] * 100:+6.0f}% {r['wm'] * 100:+7.0f}% {r['liq']:4d} {r['stops']:4d}", flush=True)
                print()

def stock_check(S, new):
    r3 = [t for t in S["R3 (R2 + A tier-1)"] if t["group"].startswith("A ")]
    print("\nA-group trades in R3 (tokenized stock/ETF check; Binance 'B'-suffix stock listings start ~Nov 2026):")
    for t in r3:
        flag = "  <-- ends in B, check" if base(t["key"]).endswith("B") and len(base(t["key"])) >= 4 else ""
        print(f"    {t['group']:10} {base(t['key']):10} {time.strftime('%Y-%m-%d', time.gmtime(t['ts']))} venues {','.join(sorted(t['venues']))}{flag}")
    try:
        ev = json.load(open("cex/events.json"))
        sb = [k for k in ev if k.startswith("A:binance:") and k.split(":")[2].endswith("B") and float(k.split(":")[3]) > 1.76e9]
        intr = {t["key"] for t in new}
        print(f"  A binance events since 2025-10 with a 'B'-suffix base: {len(sb)}; in the trade list at all: {sum(k in intr for k in sb)}; "
              f"e.g. {', '.join(k.split(':')[2] for k in sb[:12])}")
    except Exception as e:
        print("  events.json check failed:", e)

def main():
    new = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "cex/s1_trades_all.json"))
    S = sets(new)
    if QUICK:
        table("R3 (R2 + A tier-1)", S["R3 (R2 + A tier-1)"], (0.3, 0.5, 1.5)); print("done"); return
    stock_check(S, new)
    table("R3 (R2 + A tier-1)", S["R3 (R2 + A tier-1)"], (0.3, 0.5, 1.5))
    table("R2 (base + B bithumb)", S["R2 (base + B bithumb)"], (0.3,))
    table("live four (now)", S["live four (now)"], (0.3,))
    print("\nread: 'per year' = (end NAV - start) / years; '%/yr' = that over the start (fixed) or CAGR (compounding).\n"
          "OI-capped = trades cut to 2% of OI x m. Hourly closes + 5% wick for liquidation/stop. Gaps through the stop fill at the close.\ndone")

if __name__ == "__main__":
    main()
