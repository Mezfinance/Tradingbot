"""Gate-only borrow test finder (12-12, Jerome: 'what's a profitable trade right now? Let's set it up on gate and see if
it works'). READ-ONLY: public market data + (if /data/carry/.gatekey exists) the scanner's GET-only GateKey reads.
Never places orders.

For every coin with a Gate USDT spot pair, a Gate USDT perp and a Gate margin (uni) pair:
  A  rich spot:  Gate spot BID above Gate perp ASK (sell borrowed spot, long the perp, close when the gap closes)
  B  carry:      Gate perp funding paying the LONG (negative), hedged by the same borrowed-spot short
Shortlist (gap >= 1 % or long-paid funding >= 0.5 %/d), then live order books (limit 100) for each:
  gap at the VWAP of a $50 / $100 / $500 / $1k fill on both legs, depth inside 0.5 % per leg,
  last 24 h of SETTLED funding (public funding_rate history), borrow rate (signed estimate_rate when the key exists),
  edge_1d = VWAP gap - 2 x spot taker - 2 x perp taker - today's spreads (exit proxy) - 1 d borrow + 1 d funding to the long.
Fees: GATE_SPOT_FEE 0.1 %, GATE_PERP_FEE 0.05 % (repo defaults; check your own tier in the app).
Result written to /data/carry/bscan/gate_opps.json (atomic) before printing.
  python gate_opps.py [--min-gap 1] [--top 12]
"""
from __future__ import annotations
import json, os, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import borrow_scan as bs  # noqa: E402

H = "https://api.gateio.ws/api/v4"
SPOT_FEE = float(os.environ.get("GATE_SPOT_FEE", 0.1))
PERP_FEE = float(os.environ.get("GATE_PERP_FEE", 0.05))
SIZES = (50, 100, 500, 1000)
OUT = os.path.join(bs.DIR, "gate_opps.json")
f = bs.f


def vwap(levels, usd):
    """levels [(px, qty)] best first -> VWAP price for a $usd fill, or None if the book is too thin."""
    got_q = got_u = 0.0
    for p, q in levels:
        take = min(q, (usd - got_u) / p)
        got_q += take; got_u += take * p
        if got_u >= usd - 1e-9: return got_u / got_q
    return None


def depth_in(levels, pct):
    if not levels: return 0.0
    best, out = levels[0][0], 0.0
    for p, q in levels:
        if abs(p / best - 1) * 100 > pct: break
        out += p * q
    return out


def pairs(rows, mult=1.0):
    out = []
    for r in rows or []:
        p, q = (f(r.get("p")), f(r.get("s"))) if isinstance(r, dict) else (f(r[0]), f(r[1]))
        if p and q: out.append((p, abs(q) * mult))
    return out


def universe():
    spot = {x["currency_pair"][:-5]: x for x in bs.get(H + "/spot/tickers", tag="g_spot") or []
            if isinstance(x, dict) and str(x.get("currency_pair", "")).endswith("_USDT")}
    perp = {x["contract"][:-5]: x for x in bs.get(H + "/futures/usdt/tickers", tag="g_perp") or []
            if isinstance(x, dict) and str(x.get("contract", "")).endswith("_USDT")}
    con = {x["name"][:-5]: x for x in bs.get(H + "/futures/usdt/contracts", tag="g_con") or []
           if isinstance(x, dict) and str(x.get("name", "")).endswith("_USDT")}
    uni = {str(x.get("currency_pair", ""))[:-5] for x in bs.get(H + "/margin/uni/currency_pairs", tag="g_uni") or []
           if isinstance(x, dict) and str(x.get("currency_pair", "")).endswith("_USDT")}
    return spot, perp, con, uni


def screen(spot, perp, con, uni, min_gap=1.0, min_fund=0.5):
    rows = []
    for c in sorted(set(spot) & set(perp) & uni):
        sb, sa = f(spot[c].get("highest_bid")), f(spot[c].get("lowest_ask"))
        pb, pa = f(perp[c].get("highest_bid")), f(perp[c].get("lowest_ask"))
        if not (sb and sa and pb and pa): continue
        gap = (sb / pa - 1) * 100
        if gap > 25: continue                                    # same ticker, different coin/units
        iv = (f((con.get(c) or {}).get("funding_interval")) or 28800) / 3600
        fr = f(perp[c].get("funding_rate")) or 0.0
        fund_long_pd = -fr * 100 * 24 / iv                       # + = the long receives
        if gap >= min_gap or fund_long_pd >= min_fund:
            rows.append(dict(coin=c, gap_touch=round(gap, 3), fund_now_long_pd=round(fund_long_pd, 3), interval_h=iv,
                             mult=f((con.get(c) or {}).get("quanto_multiplier")) or 1.0,
                             spot_vol=f(spot[c].get("quote_volume")) or 0.0))
    return rows


def detail(r, gk=None, rate=None):
    c = r["coin"]
    sbk = bs.get(H + "/spot/order_book", {"currency_pair": f"{c}_USDT", "limit": 100}, tag="g_sbook") or {}
    pbk = bs.get(H + "/futures/usdt/order_book", {"contract": f"{c}_USDT", "limit": 100}, tag="g_pbook") or {}
    s_b, s_a = pairs(sbk.get("bids")), pairs(sbk.get("asks"))
    p_b, p_a = pairs(pbk.get("bids"), r["mult"]), pairs(pbk.get("asks"), r["mult"])
    if not (s_b and s_a and p_b and p_a): return dict(r, err="no book")
    hist = bs.get(H + "/futures/usdt/funding_rate", {"contract": f"{c}_USDT", "limit": 30}, tag="g_fh") or []
    now = time.time()
    settled = sum(-(f(x.get("r")) or 0) * 100 for x in hist if isinstance(x, dict) and now - (f(x.get("t")) or 0) <= 86400)
    spreads = (s_a[0][0] / s_b[0][0] - 1) * 100 + (p_a[0][0] / p_b[0][0] - 1) * 100
    borrow_pd = None if rate is None else rate
    out = dict(r, settled24_long=round(settled, 3), spreads=round(spreads, 3), borrow_pd=borrow_pd,
               depth_spot_bid_05=round(depth_in(s_b, 0.5)), depth_perp_ask_05=round(depth_in(p_a, 0.5)), sizes={})
    fund_1d = settled
    for usd in SIZES:
        sv, pv = vwap(s_b, usd), vwap(p_a, usd)
        if not (sv and pv): out["sizes"][usd] = None; continue
        g = (sv / pv - 1) * 100
        edge = g - 2 * SPOT_FEE - 2 * PERP_FEE - spreads - (borrow_pd or 0) + fund_1d
        out["sizes"][usd] = dict(gap=round(g, 3), edge_1d=round(edge, 3), usd_1d=round(edge / 100 * usd, 2))
    if gk is not None:
        try:
            s = gk.supply([c]).get(c)
            out["acct_borrowable"] = None if s is None else s[0]
        except Exception as e:  # noqa: BLE001
            out["acct_borrowable"] = f"err {type(e).__name__}"
    return out


def run(argv=None):
    a = argv if argv is not None else sys.argv[1:]
    min_gap = float(a[a.index("--min-gap") + 1]) if "--min-gap" in a else 1.0
    top = int(a[a.index("--top") + 1]) if "--top" in a else 12
    spot, perp, con, uni = universe()
    rows = screen(spot, perp, con, uni, min_gap)
    rows.sort(key=lambda r: -max(r["gap_touch"], r["fund_now_long_pd"]))
    gk = bs.GateKey()
    gk = gk if gk.keys else None
    rates = {}
    if gk:
        cs = [r["coin"] for r in rows[:top]]
        for i in range(0, len(cs), 10):
            d = gk.signed("/unified/estimate_rate", {"currencies": ",".join(cs[i:i + 10])}, "g_rate")
            for k, v in (d or {}).items() if isinstance(d, dict) else ():
                if f(v) is not None: rates[k] = f(v) * 2400
    det = []
    for r in rows[:top]:
        det.append(detail(r, gk, rates.get(r["coin"])))
        time.sleep(0.2)
    res = dict(ts=round(time.time()), counts=dict(spot=len(spot), perp=len(perp), uni=len(uni), shortlist=len(rows)),
               fees=dict(spot=SPOT_FEE, perp=PERP_FEE), key=bool(gk), rows=det, errs=dict(bs.LAST_ERR))
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w") as fh: json.dump(res, fh)
    os.replace(tmp, OUT)
    print(f"gate: spot {len(spot)} perp {len(perp)} margin pairs {len(uni)} | shortlist {len(rows)} | key "
          f"{'yes' if gk else 'NO (borrow rate unknown)'} | fees spot {SPOT_FEE}% perp {PERP_FEE}% per side")
    print(f"{'coin':10} {'gap%':>6} {'fund now':>8} {'fund24h':>8} {'borrow':>7} {'sprd':>5} {'dep$ s/p':>13} "
          f"{'$100 gap':>8} {'edge1d%':>8} {'$1k edge':>8} {'acct borrow':>11}")
    for d in det:
        if d.get("err"): print(f"{d['coin']:10} {d['err']}"); continue
        s1, s3 = d["sizes"].get(100) or {}, d["sizes"].get(1000) or {}
        print(f"{d['coin']:10} {d['gap_touch']:>6.2f} {d['fund_now_long_pd']:>8.2f} {d['settled24_long']:>8.2f} "
              f"{'?' if d['borrow_pd'] is None else round(d['borrow_pd'], 3):>7} {d['spreads']:>5.2f} "
              f"{d['depth_spot_bid_05']:>6,}/{d['depth_perp_ask_05']:<6,} {s1.get('gap', '-'):>8} {s1.get('edge_1d', '-'):>8} "
              f"{s3.get('edge_1d', '-'):>8} {str(d.get('acct_borrowable', '-')):>11}")
    print("fund = %/day paid TO the long (negative funding). edge1d = gap at $100 VWAP - fees both ways - today's spreads"
          " - 1 day borrow + last 24 h settled funding. errors:", json.dumps(res["errs"])[:300])
    return res


if __name__ == "__main__":
    run()
