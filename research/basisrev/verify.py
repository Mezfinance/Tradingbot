"""Step 2b: are the study's perp-spot gap trades real at bid/ask? (12-08, Jerome)

The bar study prices both legs on 1m CLOSES (last prints). This re-prices each saved trade on the venues' own
historical TRADE TAPES in the minute after the signal close (when we would really fill), using only trades on the
side we would hit:
  - selling a leg = taker-SELL prints (they hit the bid), buying a leg = taker-BUY prints (they lift the ask)
so the gap we could actually lock is ln(sell VWAP of the rich leg / buy VWAP of the cheap leg), and the same at exit
the other way round. The book spread is then inside the prices; fees, funding (from the row) and borrow are added
as in study.py. A leg with no history API (Bybit) keeps its bar close and is marked 'bar'.

It also de-duplicates: one spot spike shows up against every venue's perp (PS-x) plus the same-venue perp
(PS-same), but the spot liquidity can only be sold once. Trades on the same spot market whose entries fall within
--cluster-min minutes of the first are one event; the kept trade is the same-venue perp if present, else the pair
with the biggest size cap (both decided at entry, no look-ahead).

Usage (on the helper, after `study.py ... --kinds PS-same,PS-x --save-trades /tmp/br/trades.jsonl.gz`):
    python verify.py --dir /tmp/br --trades /tmp/br/trades.jsonl.gz [--drop ONDO] [--max-events 400] > verify.out
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import statistics as st
import sys
import time
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "cexwash"))
import tapes  # noqa: E402
from tapes import f, get  # noqa: E402

COLS = ["kind", "ci", "half", "net", "gain", "fund", "cap", "hold", "z", "fal", "qmin", "newf", "name", "needs", "e", "xi"]


# ------------------------------------------------------------------ tapes: [(ts_s, price, base_qty, taker_side +1 buy / -1 sell)]
ARCHIVE_DIR = "/tmp/br/aggt"      # set from --dir in main()
_DAY = {}                          # (symbol, day) -> (ts list, price, qty, side) sorted; small LRU


def _fapi_day(sym, day):
    """One UTC day of Binance USD-M aggTrades from the public archive (data.binance.vision), cached on disk and
    the last 3 days in memory. fapi /aggTrades only serves startTime queries for the past 48 h (HTTP 400 beyond)."""
    import bisect  # noqa: F401
    import io
    import zipfile
    from array import array
    key = (sym, day)
    if key in _DAY:
        return _DAY[key]
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    fn = os.path.join(ARCHIVE_DIR, f"{sym}-aggTrades-{day}.zip")
    if not os.path.exists(fn) or os.path.getsize(fn) == 0:
        url = f"https://data.binance.vision/data/futures/um/daily/aggTrades/{sym}/{sym}-aggTrades-{day}.zip"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": tapes.UA["User-Agent"]})
            with urllib.request.urlopen(req, timeout=120, context=tapes._CTX) as r:
                blob = r.read()
        except Exception as e:  # noqa: BLE001
            tapes.LAST_ERR["binance_perp"] = f"archive {type(e).__name__}: {str(e)[:60]} {url[:90]}"
            return None
        with open(fn + ".part", "wb") as fh:
            fh.write(blob)
        os.replace(fn + ".part", fn)
    ts, px, qt, sd = array("d"), array("d"), array("d"), array("b")
    try:
        with zipfile.ZipFile(fn) as z:
            with z.open(z.namelist()[0]) as fh:
                for line in io.TextIOWrapper(fh):
                    c = line.rstrip().split(",")
                    if len(c) < 7 or not c[0][:1].isdigit():
                        continue          # header row (newer files)
                    ts.append(int(c[5]) / 1000); px.append(float(c[1])); qt.append(float(c[2]))
                    sd.append(-1 if c[6].strip().lower() in ("true", "1") else 1)
    except (OSError, zipfile.BadZipFile, ValueError) as e:
        tapes.LAST_ERR["binance_perp"] = f"archive read {type(e).__name__}: {str(e)[:60]} {fn}"
        return None
    if len(_DAY) >= 3:
        _DAY.pop(next(iter(_DAY)))
    _DAY[key] = (ts, px, qt, sd)
    return _DAY[key]


def tape_binance_archive(m, a, b):
    import bisect
    out = []
    for day in sorted({time.strftime("%Y-%m-%d", time.gmtime(t)) for t in (a, b - 0.001)}):
        d = _fapi_day(m["s"], day)
        if not d:
            continue
        ts, px, qt, sd = d
        i, j = bisect.bisect_left(ts, a), bisect.bisect_left(ts, b)
        out += [(ts[k], px[k], qt[k], sd[k]) for k in range(i, j)]
    return out


def tape_binance(m, a, b):
    if not m["m"].endswith("spot") and time.time() - a > 46 * 3600:
        return tape_binance_archive(m, a, b)
    host, path = (("https://api.binance.com", "/api/v3/aggTrades") if m["m"].endswith("spot")
                  else ("https://fapi.binance.com", "/fapi/v1/aggTrades"))
    out, start = [], int(a * 1000)
    while start < b * 1000 and len(out) < 20000:
        rows = get(host + path, {"symbol": m["s"], "startTime": start, "endTime": int(b * 1000) - 1, "limit": 1000},
                   tag=m["m"]) or []
        if not isinstance(rows, list) or not rows:
            break
        out += [(r["T"] / 1000, f(r["p"]), f(r["q"]), -1 if r["m"] else 1) for r in rows]
        if len(rows) < 1000:
            break
        start = rows[-1]["T"] + 1
        time.sleep(0.15)
    return out


def tape_bitget(m, a, b):
    spot = m["m"].endswith("spot")
    url = ("https://api.bitget.com/api/v2/spot/market/fills-history" if spot
           else "https://api.bitget.com/api/v2/mix/market/fills-history")
    out, end = [], int(b * 1000) - 1
    while end > a * 1000 and len(out) < 20000:
        p = {"symbol": m["s"], "startTime": int(a * 1000), "endTime": end, "limit": 1000}
        if not spot:
            p["productType"] = "USDT-FUTURES"
        rows = (get(url, p, tag=m["m"]) or {}).get("data") or []
        if not rows:
            break
        out += [(int(r["ts"]) / 1000, f(r["price"]), f(r["size"]), 1 if r["side"].lower() == "buy" else -1) for r in rows]
        if len(rows) < 1000:
            break
        end = min(int(r["ts"]) for r in rows) - 1
        time.sleep(0.15)
    return out


def tape_okx(m, a, b):
    mult = m.get("mult", 1.0) if m["m"].endswith("perp") else 1.0
    out, after = [], int(b * 1000)
    for _ in range(200):
        rows = (get("https://www.okx.com/api/v5/market/history-trades", {"instId": m["s"], "type": 2, "after": after,
                                                                         "limit": 100}, tag=m["m"]) or {}).get("data") or []
        if not rows:
            break
        out += [(int(r["ts"]) / 1000, f(r["px"]), f(r["sz"]) * mult, 1 if r["side"] == "buy" else -1) for r in rows]
        after = min(int(r["ts"]) for r in rows)
        if after <= a * 1000 or len(rows) < 100:
            break
        time.sleep(0.12)
    return [x for x in out if a <= x[0] < b]


def tape_gate(m, a, b):
    if m["m"].endswith("spot"):
        rows = get("https://api.gateio.ws/api/v4/spot/trades", {"currency_pair": m["s"], "from": int(a), "to": int(b),
                                                               "limit": 1000}, tag=m["m"]) or []
        return [(f(r["create_time_ms"]) / 1000, f(r["price"]), f(r["amount"]), 1 if r["side"] == "buy" else -1)
                for r in rows if isinstance(r, dict)]
    rows = get("https://api.gateio.ws/api/v4/futures/usdt/trades", {"contract": m["s"], "from": int(a), "to": int(b),
                                                                   "limit": 1000}, tag=m["m"]) or []
    mult = m.get("mult", 1.0)
    return [(f(r["create_time"]), f(r["price"]), abs(f(r["size"])) * mult, 1 if f(r["size"]) > 0 else -1)
            for r in rows if isinstance(r, dict)]


TAPE = {"binance": tape_binance, "bitget": tape_bitget, "okx": tape_okx, "gate": tape_gate}


def side_vwap(m, a, widen=3):
    """{+1: (buy VWAP, $), -1: (sell VWAP, $)} over [a, a+60) widened to 3 minutes if a side is empty; None = no API."""
    fn = TAPE.get(m["m"].split("_")[0])
    if fn is None:
        return None
    res = {}
    tapes.LAST_ERR.pop(m["m"], None)
    for w in (1, widen):
        tr = fn(m, a, a + 60 * w)
        res = {}
        for sd in (1, -1):
            px = [(p, q) for _, p, q, s in tr if s == sd and p and q]
            usd = sum(p * q for p, q in px)
            if usd > 0:
                res[sd] = (usd / sum(q for _, q in px), usd)
        if len(res) == 2:
            break
    return res


_BARS = {}


def bar_close(d, t0u, m, ts):
    """1m bar close of the minute holding ts (or the last one before it, up to 3 min); None if missing."""
    key = (m["m"], m["s"])
    if key not in _BARS:
        try:
            with gzip.open(os.path.join(d, "bars", m["m"], m["s"].replace("/", "_") + ".json.gz"), "rt") as fh:
                _BARS[key] = json.load(fh)["c"]
        except (OSError, ValueError, KeyError):
            _BARS[key] = []
    c, i = _BARS[key], int((ts - t0u) // 60)
    return next((c[j] for j in range(i, max(i - 4, -1), -1) if 0 <= j < len(c) and c[j]), None)


LEVEL_MAX = 0.25     # |median ln(A/B)| over the 24 h before entry above this (x1.28) = not the same coin / units;
                     # never applied to same-venue perp/spot (a day-long spot premium there IS the effect traded)
FAR_PTS = 0.03       # tape net vs bar net differ by more than this: flagged in the table and summary


def base_level(d, t0u, ma, mb, ts):
    """Median ln(A/B) on bar closes, hourly over the 24 h before ts (the spike itself is left out)."""
    v = []
    for h in range(2, 26):
        ca, cb = bar_close(d, t0u, ma, ts - h * 3600), bar_close(d, t0u, mb, ts - h * 3600)
        if ca and cb:
            v.append(math.log(ca / cb))
    return st.median(v) if v else None
PX_MAX = 0.15        # tape VWAP vs that market's own bar close: off by more = bad print / wrong units


def bar_side(d, t0u, m, ts):
    """No trade history (Bybit): the 1m bar close of that minute (or the last one before it, up to 3 min),
    +- the ticker half-spread as the ask/bid; volume unknown (inf)."""
    px = bar_close(d, t0u, m, ts)
    if not px:
        return {}
    hs = ((m["ask"] / m["bid"] - 1) / 2) if m.get("bid") and m.get("ask") else 0.0005
    return {1: (px * (1 + hs), float("inf")), -1: (px * (1 - hs), float("inf"))}


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="/tmp/br")
    ap.add_argument("--trades", default="/tmp/br/trades.jsonl.gz")
    ap.add_argument("--kinds", default="PS-same,PS-x")
    ap.add_argument("--drop", default="", help="comma bases to leave out (e.g. ONDO, one print)")
    ap.add_argument("--cluster-min", type=int, default=10)
    ap.add_argument("--borrow-pd", type=float, default=0.44)
    ap.add_argument("--borrow-file", default="", help="binborrow.py JSON: Binance daily borrow rate at each entry day "
                    "(binance spot legs only; else --borrow-pd)")
    ap.add_argument("--vol-frac", type=float, default=0.25, help="fill at most this share of the side's $ in the minute")
    ap.add_argument("--max-events", type=int, default=400)
    ap.add_argument("--pairs", default="", help="keep only these perp/spot market pairs, e.g. bybit_perp/binance_spot")
    ap.add_argument("--hedge", default="", help="perp market of a standing short hedge on the spot inventory "
                    "(e.g. bybit_perp): its funding over the whole window is charged per base at the base's max cap")
    a = ap.parse_args()
    global ARCHIVE_DIR
    ARCHIVE_DIR = os.path.join(a.dir, "aggt")

    bfile = {}
    if a.borrow_file:
        try:
            bfile = json.load(open(a.borrow_file)).get("assets") or {}
            print(f"borrow file {a.borrow_file}: {len(bfile)} assets", flush=True)
        except (OSError, ValueError) as e:
            print(f"borrow file {a.borrow_file} unreadable ({e}); using --borrow-pd {a.borrow_pd}%/d", flush=True)
    brw_used = {}

    def borrow_rate(base, spot_m, ts):
        """daily fraction: Binance history rate on/before the entry day, else its rate now, else --borrow-pd."""
        b = bfile.get(base) if spot_m.startswith("binance") else None
        if b:
            h = [r for t, r in b.get("hist") or [] if t / 1000 <= ts + 86400]
            r = h[-1] if h else (b.get("daily_now") or b.get("next_daily"))
            if r is not None:
                brw_used.setdefault(base, (r, b.get("borrowable"), b.get("pool"), b.get("price")))
                return r
        return a.borrow_pd / 100

    uni = json.load(open(os.path.join(a.dir, "universe.json")))
    t0u, days = uni["t0"], (uni["t1"] - uni["t0"]) / 86400
    mk = {(m["m"], m["base"]): m for m in uni["markets"]}
    kinds, drop = set(a.kinds.split(",")), {x.upper() for x in a.drop.split(",") if x}
    rows = []
    with gzip.open(a.trades, "rt") as fh:
        for line in fh:
            r = dict(zip(COLS, json.loads(line)))
            base, pair = r["name"].split(" ", 1)
            r["base"], (r["ma"], r["mb"]) = base, pair.split("/")
            pairs = {x for x in a.pairs.split(",") if x}
            if r["kind"] in kinds and base not in drop and (not pairs or pair in pairs):
                rows.append(r)
    print(f"basisrev verify | {len(rows)} saved {a.kinds} trades (dropped {sorted(drop) or '-'}) | window {days:.1f} d", flush=True)

    # ---- de-duplicate per spot spike
    rows.sort(key=lambda r: (r["mb"], r["base"], r["e"]))
    events, cur = [], []
    for r in rows:
        if cur and (r["mb"], r["base"]) == (cur[0]["mb"], cur[0]["base"]) and r["e"] - cur[0]["e"] <= a.cluster_min:
            cur.append(r)
        else:
            if cur:
                events.append(cur)
            cur = [r]
    if cur:
        events.append(cur)
    keep = []
    for ev in events:
        same = [r for r in ev if r["kind"] == "PS-same"]
        keep.append(same[0] if same else max(ev, key=lambda r: (r["cap"], -r["e"])))

    def usd_d(rs):
        return sum(r["net"] * r["cap"] for r in rs) / days

    print(f"\n== DEDUP == raw {len(rows)} trades ${usd_d(rows):,.0f}/d (bar prices) -> {len(keep)} spot events "
          f"${usd_d(keep):,.0f}/d | halves ${usd_d([r for r in keep if not r['half']]) * 2:,.0f} / "
          f"${usd_d([r for r in keep if r['half']]) * 2:,.0f} per day", flush=True)

    # ---- re-price on tapes (biggest $ first)
    keep.sort(key=lambda r: -abs(r["net"] * r["cap"]))
    keep = keep[:a.max_events]
    print(f"\n== RE-PRICED on trade tapes ({len(keep)} events; fill minute = the minute after the signal close) ==")
    print("  base     pair                         entry UTC      bar_grs tp_lvl | bar_net  ex_net | sell$/min  cap   used | legs")
    res = []
    for k, r in enumerate(keep):
        ma, mb = mk.get((r["ma"], r["base"])), mk.get((r["mb"], r["base"]))
        if not ma or not mb:
            continue
        ta, tx = t0u + (r["e"] + 1) * 60, t0u + (r["xi"] + 1) * 60
        # needs > 0: spot (B) short -> B rich: sell B / buy A at entry, reverse at exit; else A rich
        rich, cheap = (mb, ma) if r["needs"] else (ma, mb)
        lvl = base_level(a.dir, t0u, ma, mb, ta)
        same_venue = ma["m"].split("_")[0] == mb["m"].split("_")[0]
        if lvl is not None and abs(lvl) > LEVEL_MAX and not same_venue:
            # same ticker, prices apart all day: different coins or a unit/contract bug; the study's trailing-mean
            # deviation hides a constant level, so these pairs can show 'gaps' that are just two coins moving
            res.append(dict(r, mode="level", ex_net=None, used=0, lvl=lvl))
            print(f"  {r['base']:8s} {r['ma'] + '/' + r['mb']:28s} {time.strftime('%m-%d %H:%M', time.gmtime(ta))}  "
                  f"LEVEL {r['ma']}/{r['mb']} sat {lvl * 100:+.1f}% apart over the prior 24 h "
                  f"(x{math.exp(lvl):.3g}): not the same coin, left out", flush=True)
            continue
        try:
            re_, ce_ = side_vwap(rich, ta), side_vwap(cheap, ta)
            rx_, cx_ = side_vwap(rich, tx), side_vwap(cheap, tx)
        except Exception as e:  # noqa: BLE001
            print(f"  {r['base']} ERROR {type(e).__name__}: {e}")
            continue
        legs = []
        for nm, v in (("rich", re_), ("cheap", ce_)):
            legs.append(f"{nm}:{'bar' if v is None else ('ok' if len(v) == 2 else 'thin')}")
        if re_ is None or rx_ is None:
            mode = "bar-leg"          # the spiking leg itself has no tape: can't verify
        else:
            mode = "tape"
            if ce_ is None:
                ce_ = bar_side(a.dir, t0u, cheap, ta)
            if cx_ is None:
                cx_ = bar_side(a.dir, t0u, cheap, tx)
        try:
            if mode == "tape":
                bad = []
                for lab, mm, v, tt in (("rich", rich, re_, ta), ("cheap", cheap, ce_, ta),
                                       ("rich", rich, rx_, tx), ("cheap", cheap, cx_, tx)):
                    bc = bar_close(a.dir, t0u, mm, tt)
                    for sd in (1, -1):
                        if bc and sd in v and abs(math.log(v[sd][0] / bc)) > PX_MAX:
                            bad.append(f"{lab} {mm['m']} tape {v[sd][0]:.6g} vs bar {bc:.6g}")
                if bad:
                    res.append(dict(r, mode="bad-px", ex_net=None, used=0))
                    print(f"  {r['base']:8s} {r['ma'] + '/' + r['mb']:28s} {time.strftime('%m-%d %H:%M', time.gmtime(ta))}  "
                          f"BAD-PX {'; '.join(sorted(set(bad)))}: left out", flush=True)
                    continue
                ent = math.log(re_[-1][0] / ce_[1][0])       # sell rich at bid prints, buy cheap at ask prints
                ext = math.log(rx_[1][0] / cx_[-1][0])       # buy rich back at ask prints, sell cheap at bid prints
                side_usd = re_[-1][1]
            else:
                raise KeyError
        except (KeyError, ZeroDivisionError, TypeError, ValueError):
            miss = []
            if mode == "tape":
                for lab, v, sd in (("entry-rich-sell", re_, -1), ("entry-cheap-buy", ce_, 1),
                                   ("exit-rich-buy", rx_, 1), ("exit-cheap-sell", cx_, -1)):
                    if not v or sd not in v:
                        miss.append(lab + ("(no prints)" if not v else ""))
                errs = {tapes.LAST_ERR.get(x["m"], "")[:90] for x in (rich, cheap)} - {""}
                if errs:
                    miss.append("err " + " | ".join(sorted(errs)))
            legs.append("miss: " + ", ".join(miss))
            res.append(dict(r, mode="no-fill" if mode == "tape" else "bar-leg", ex_net=None, used=0, miss=miss))
            print(f"  {r['base']:8s} {r['ma'] + '/' + r['mb']:28s} {time.strftime('%m-%d %H:%M', time.gmtime(ta))}  "
                  f"{'':>7s} {'':>6s} | {r['net'] * 100:+6.2f}%  {'-':>6s} | {'':>9s} {r['cap']:5.0f} {0:6.0f} | "
                  f"{' '.join(legs)} {mode}")
            continue
        fee = 2 * (ma["fee"] + mb["fee"])
        borrow = borrow_rate(r["base"], r["mb"], ta) * (r["xi"] - r["e"]) / 1440 if r["needs"] else 0.0
        ex_gross = ent - ext
        ex_net = ex_gross - fee + r["fund"] - borrow
        used = min(r["cap"], a.vol_frac * side_usd)
        far = abs(ex_net - r["net"]) > FAR_PTS
        if far:
            legs.append(f"FAR(tape-bar {(ex_net - r['net']) * 100:+.1f} pts)")
        res.append(dict(r, mode="tape", ex_net=ex_net, ex_gross=ex_gross, ent=ent, used=used, side_usd=side_usd,
                        legs=" ".join(legs), far=far))
        print(f"  {r['base']:8s} {r['ma'] + '/' + r['mb']:28s} {time.strftime('%m-%d %H:%M', time.gmtime(ta))}  "
              f"{r['gain'] * 100:+6.2f}% {ent * 100:+5.2f}% | {r['net'] * 100:+6.2f}% {ex_net * 100:+6.2f}% | "
              f"{side_usd:9,.0f} {r['cap']:5.0f} {used:6.0f} | {' '.join(legs)}", flush=True)
        if (k + 1) % 50 == 0:
            print(f"  ... {k + 1}/{len(keep)}", flush=True)

    tp = [x for x in res if x["mode"] == "tape"]
    why = {}
    for x in res:
        for w in x.get("miss") or []:
            k = w.split("(")[0] if not w.startswith("err") else "http error"
            why[k] = why.get(k, 0) + 1
    if why:
        print("  no-fill reasons: " + ", ".join(f"{k} {v}" for k, v in sorted(why.items(), key=lambda kv: -kv[1])))
    print(f"\n== SUMMARY == events re-priced {len(tp)} | no fill on a side {sum(x['mode'] == 'no-fill' for x in res)} | "
          f"rich (spiking) leg without history API, not verifiable {sum(x['mode'] == 'bar-leg' for x in res)} | "
          f"cheap leg priced on bar close +- ticker half-spread (Bybit) {sum(1 for x in tp if 'cheap:bar' in x.get('legs', ''))}")
    lv, bp = [x for x in res if x["mode"] == "level"], [x for x in res if x["mode"] == "bad-px"]
    fr = [x for x in res if x.get("far")]
    print(f"  FAR (tape net vs bar net > {FAR_PTS * 100:.0f} pts, kept in totals, check by hand): {len(fr)} events, "
          f"tape ${sum(x['ex_net'] * x['used'] for x in fr) / days:,.0f}/d [{', '.join(sorted({x['base'] for x in fr})) or '-'}]")
    print(f"  left out: LEVEL (pair > {LEVEL_MAX:.0%} apart over the prior 24 h, cross-venue only = different coins) {len(lv)} events, "
          f"bar ${sum(x['net'] * x['cap'] for x in lv) / days:,.0f}/d [{', '.join(sorted({x['base'] for x in lv})) or '-'}] | "
          f"BAD-PX (tape VWAP > {PX_MAX:.0%} off its own bar close) {len(bp)} events, "
          f"bar ${sum(x['net'] * x['cap'] for x in bp) / days:,.0f}/d [{', '.join(sorted({x['base'] for x in bp})) or '-'}]")
    if tp:
        bn, en = [x["net"] * 100 for x in tp], [x["ex_net"] * 100 for x in tp]
        print(f"  bar net   mean {st.mean(bn):+.2f}% med {st.median(bn):+.2f}% win {sum(v > 0 for v in bn) / len(bn) * 100:.0f}%")
        print(f"  tape net  mean {st.mean(en):+.2f}% med {st.median(en):+.2f}% win {sum(v > 0 for v in en) / len(en) * 100:.0f}%")
        for h in (0, 1):
            hh = [x for x in tp if x["half"] == h]
            if hh:
                print(f"  half {h + 1}: n {len(hh)} tape net mean {st.mean(x['ex_net'] for x in hh) * 100:+.2f}% "
                      f"$ {sum(x['ex_net'] * x['used'] for x in hh) / days * 2:,.0f}/d")
        print(f"  $/d at min(depth cap, {a.vol_frac:.0%} of the sell-side $ in the fill minute): "
              f"tape ${sum(x['ex_net'] * x['used'] for x in tp) / days:,.0f}/d vs bar ${sum(x['net'] * x['cap'] for x in tp) / days:,.0f}/d "
              f"(same events)")
        for nd, lab in ((2, "short spot, borrow unknown/none"), (1, "short spot, borrowable"), (0, "no short spot leg")):
            hh = [x for x in tp if x["needs"] == nd]
            if hh:
                print(f"  {lab:32s} n {len(hh):4d} tape net mean {st.mean(x['ex_net'] for x in hh) * 100:+.2f}% "
                      f"$ {sum(x['ex_net'] * x['used'] for x in hh) / days:,.0f}/d")
        byb = {}
        for x in tp:
            byb.setdefault(x["base"], []).append(x)
        print("  by base (tape $/d): " + ", ".join(f"{b} {sum(x['ex_net'] * x['used'] for x in v) / days:+,.0f} (n{len(v)})"
                                                  for b, v in sorted(byb.items(), key=lambda kv: -sum(x['ex_net'] * x['used'] for x in kv[1]))[:20]))
        byv = {}
        for x in tp:
            byv.setdefault(x["ma"], []).append(x)
        print("  by long/perp leg (one leg per spot spike, biggest cap kept): " + ", ".join(
            f"{v} n{len(xs)} {st.mean(x['ex_net'] for x in xs) * 100:+.2f}% ${sum(x['ex_net'] * x['used'] for x in xs) / days:+,.0f}/d"
            for v, xs in sorted(byv.items(), key=lambda kv: -len(kv[1]))))
        if bfile:
            print("\n== BINANCE BORROW (from --borrow-file; short-spot events on Binance spot) ==")
            for b in sorted({x["base"] for x in tp if x["needs"] and x["mb"].startswith("binance")}):
                xs = [x for x in tp if x["base"] == b and x["needs"] and x["mb"].startswith("binance")]
                r, ok, pool, prc = brw_used.get(b, (None, None, None, None))
                print(f"  {b:10s} n{len(xs):3d} tape ${sum(x['ex_net'] * x['used'] for x in xs) / days:+8,.1f}/d | "
                      + (f"rate used {r * 100:.3f}%/d, borrowable {ok}, platform pool "
                         + (f"${pool * prc:,.0f}" if pool and prc else "-") if r is not None
                         else f"NOT IN FILE (charged {a.borrow_pd}%/d)")
                      + f" | max size used ${max(x['used'] for x in xs):,.0f}")
    if a.hedge and tp:
        # standing short perp hedge on spot inventory held for the whole window, sized at the base's biggest cap
        print(f"\n== STANDING HEDGE ({a.hedge} short held all {days:.1f} d on each traded base, size = its max cap) ==")
        tot_tr = tot_h = 0.0
        for b in sorted({x["base"] for x in tp}):
            xs = [x for x in tp if x["base"] == b]
            size = max(x["cap"] for x in xs)
            m = mk.get((a.hedge, b))
            fsum, nf = None, 0
            if m:
                pth = os.path.join(a.dir, "bars", a.hedge, m["s"].replace("/", "_") + ".json.gz")
                try:
                    with gzip.open(pth, "rt") as fh:
                        fu = [(t, r) for t, r in (json.load(fh).get("fund") or []) if uni["t0"] < t <= uni["t1"]]
                    fsum, nf = sum(r for _, r in fu), len(fu)
                except (OSError, ValueError):
                    pass
            tr = sum(x["ex_net"] * x["used"] for x in xs) / days
            hd = (fsum or 0.0) * size / days   # a short receives +rate: negative funding = cost
            tot_tr, tot_h = tot_tr + tr, tot_h + hd
            print(f"  {b:10s} size ${size:7,.0f} | trades ${tr:+8,.1f}/d | hedge funding "
                  + (f"{fsum * 100:+6.2f}% over window ({nf} prints) ${hd:+8,.1f}/d" if fsum is not None else "no perp data -> 0")
                  + f" | net ${tr + hd:+8,.1f}/d")
        print(f"  TOTAL trades ${tot_tr:+,.0f}/d + hedge ${tot_h:+,.0f}/d = ${tot_tr + tot_h:+,.0f}/d "
              f"(bases chosen with hindsight: only coins that spiked are listed)")
    print("\nDONE")


if __name__ == "__main__":
    main()
