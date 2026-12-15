"""IPO short book with a MARKET HEDGE: each short paired with a long ETF leg (QQQ / IWM / SPY) over the same dates
(12-16, Jerome after the Sharpe report (0.5-0.8 at rf 4%, DD -30..-58%): 'worth hedging the shorts' / 'and seeing
what happens').

Stages (Mac, stdlib + curl_cffi like ipo_short's ycffi source):
  etf     one Yahoo daily chart call per ETF (2018-06 .. today, ADJUSTED close so dividends count) -> DIR/etf/<ETF>.json
          (atomic; skipped when the saved file is < 4 days old unless --refresh)
  report  same book as ipo_sharpe.py (deal >= $500M, short bar 62 close, 6m exit, no stop, 5%/yr borrow, 0.3% cost,
          10% x L of NAV per trade <= 2% ADV, open shorts <= L x NAV, fixed NAV, daily mark-to-market) for every hedge:
            none           unhedged (= ipo_sharpe.py)
            <ETF> b1       long ETF $ = short $ (beta 1)
            <ETF> bT       long ETF $ = beta x short $, beta = OLS of the IPO's daily returns on the ETF's over bars 1..62
                           (only data known at entry; >= 20 common days else 1.0; clipped to 0..--beta-max 3)
          ETF leg: no borrow, --hcost 0.02% round trip, marked at each close (missing day = last close).
          Per trade hedged net = ipo_stops.net (short capped at -100%) + beta x (ETF exit / ETF entry - 1) - beta x hcost.
          Prints per-trade mean / median / win / 95% month-block bootstrap / P(mean>0) per hedge, then the book table
          (%/yr, vol, Sharpe rf0/rf4, Sortino, max DD, monthly Sharpe, peak short open, peak GROSS open, book beta to
          SPY). Margin room counts the short leg only by default; --gross-room counts short + hedge against L x NAV.
          -> DIR/hedge.txt (atomic).
"""
import argparse, bisect, datetime as dt, json, math, os, statistics, sys, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ipo_short as S  # noqa: E402
import ipo_stops as T  # noqa: E402
import ipo_sharpe as SH  # noqa: E402

ETFS = ["QQQ", "IWM", "SPY"]


def save_atomic(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, p)


def fetch_etf(t, start="2018-06-01"):
    if S.CF["s"] is None:
        from curl_cffi import requests as cr
        S.CF["s"] = cr.Session(impersonate="chrome")
        try:
            S.CF["s"].get("https://fc.yahoo.com/", timeout=12)
        except Exception:
            pass
    d0 = dt.date.fromisoformat(start)
    p1 = int(dt.datetime(d0.year, d0.month, d0.day).timestamp())
    p2 = int(time.time()) + 86400
    last = None
    for host in S.YAHOO_HOSTS:
        url = S.BAR_URL.format(host=host, t=t, p1=p1, p2=p2)
        try:
            r = S.CF["s"].get(url, timeout=20)
        except Exception as e:
            last = repr(e)[:120]; continue
        if r.status_code != 200:
            last = f"HTTP {r.status_code}"; continue
        res = (r.json().get("chart") or {}).get("result") or []
        if not res:
            last = "no result"; continue
        x = res[0]; ts = x.get("timestamp") or []
        q = ((x.get("indicators") or {}).get("quote") or [{}])[0]
        adj = (((x.get("indicators") or {}).get("adjclose") or [{}])[0]).get("adjclose") or [None] * len(ts)
        out = []
        for i, s in enumerate(ts):
            c = adj[i] if adj[i] is not None else (q.get("close") or [None] * len(ts))[i]
            if c is None:
                continue
            out.append([dt.datetime.fromtimestamp(s, dt.timezone.utc).date().isoformat(), c])
        if out:
            return {"t": t, "closes": out, "adjusted": any(a is not None for a in adj), "fetched": time.time()}
        last = "no closes"
    raise RuntimeError(f"{t}: {last}")


def stage_etf(a):
    os.makedirs(f"{a.dir}/etf", exist_ok=True)
    for t in a.etfs.split(","):
        p = f"{a.dir}/etf/{t}.json"
        if os.path.exists(p) and not a.refresh and time.time() - json.load(open(p)).get("fetched", 0) < 4 * 86400:
            js = json.load(open(p)); print(f"{t}: saved ({len(js['closes'])} days, {js['closes'][0][0]} .. {js['closes'][-1][0]})"); continue
        for k in range(4):
            try:
                js = fetch_etf(t); break
            except Exception as e:
                print(f"{t}: try {k + 1} failed: {e}", flush=True); time.sleep(20 * (k + 1))
        else:
            print(f"{t}: FAILED, rerun etf later"); continue
        save_atomic(p, js)
        print(f"{t}: {len(js['closes'])} days, {js['closes'][0][0]} .. {js['closes'][-1][0]}, adjusted={js['adjusted']}", flush=True)
    print("etf done")


class Px:
    def __init__(self, closes):
        self.d = [c[0] for c in closes]; self.c = [c[1] for c in closes]

    def at(self, day):  # close on or before day
        k = bisect.bisect_right(self.d, day) - 1
        return self.c[k] if k >= 0 else None


def trailing_beta(r, i, px, beta_max):
    b = r["bars"]; xs, ys = [], []
    for m in range(2, min(i, len(b) - 1) + 1):
        e0, e1 = px.at(b[m - 1][0]), px.at(b[m][0])
        if not e0 or not e1 or b[m - 1][4] <= 0 or b[m][0] not in px.d:
            continue
        ys.append(b[m][4] / b[m - 1][4] - 1); xs.append(e1 / e0 - 1)
    if len(xs) < 20:
        return 1.0
    mx, my = statistics.mean(xs), statistics.mean(ys)
    v = sum((x - mx) ** 2 for x in xs)
    if v <= 0:
        return 1.0
    return min(beta_max, max(0.0, sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / v))


def run(trs, days, nav, lev, size, adv_pct, borrow, cost, hk, px, hcost, gross_room, spy):
    """hk = None (unhedged) or the trade key holding the hedge beta; px = Px of the hedge ETF."""
    d0 = dt.date.fromisoformat
    open_, taken = [], []
    for t in sorted(trs, key=lambda t: t["d0"]):
        if hk and px.at(t["d0"]) is None:
            continue
        bt = t[hk] if hk else 0.0
        mult = 1 + bt if gross_room else 1.0
        open_ = [o for o in open_ if o[0] > t["d0"]]
        room = (lev * nav - sum(o[1] for o in open_)) / mult
        want = min(size / 100 * lev * nav, adv_pct / 100 * t["adv"])
        n = min(want, room)
        if n < 1000:
            continue
        open_.append((t["d1"], n * mult)); taken.append((t, n, bt))
    pnl = [0.0] * len(days)
    for t, n, bt in taken:
        a = bisect.bisect_left(days, t["d0"])
        e0 = px.at(t["d0"]) if hk else None
        pnl_t = [-n * cost / 100 - n * bt * hcost / 100]
        mk = dict(t["marks"]); last = 0.0
        for j in range(a + 1, len(days)):
            if days[j] > t["d1"]:
                break
            last = mk.get(days[j], last)
            bor = borrow / 100 * (d0(days[j]) - d0(t["d0"])).days / 365
            v = n * max(-1.0, last - bor - cost / 100)
            if hk:
                v += n * bt * (px.at(days[j]) / e0 - 1 - hcost / 100)
            pnl_t.append(v)
        fin = pnl_t[-1]
        for j in range(len(pnl_t)):
            pnl[a + j] += pnl_t[j]
        for j in range(a + len(pnl_t), len(days)):
            pnl[j] += fin
    rets = [(pnl[j] - (pnl[j - 1] if j else 0.0)) / nav for j in range(len(days))]
    eq = [nav + p for p in pnl]
    pk, dd = eq[0], 0.0
    for x in eq:
        pk = max(pk, x); dd = min(dd, x / pk - 1)
    yrs = max(0.5, (d0(days[-1]) - d0(days[0])).days / 365.25)
    m, sd = statistics.mean(rets), statistics.pstdev(rets)
    dn = math.sqrt(sum(min(0.0, r) ** 2 for r in rets) / len(rets))
    ann = 252 * m
    me = {}
    for d, x in zip(days, eq):
        me[d[:7]] = x
    mv = list(me.values()); mr = [(mv[i] - mv[i - 1]) / nav for i in range(1, len(mv))]
    msd = statistics.pstdev(mr) if len(mr) > 1 else 0
    f = lambda rf: (ann - rf) / (sd * math.sqrt(252)) if sd else float("nan")
    fm = lambda rf: (statistics.mean(mr) * 12 - rf) / (msd * math.sqrt(12)) if msd else float("nan")
    # book beta to SPY on daily returns (days where SPY has a close and the previous day too)
    xs, ys = [], []
    for j in range(1, len(days)):
        if days[j] in spy.d and days[j - 1] in spy.d:
            xs.append(spy.at(days[j]) / spy.at(days[j - 1]) - 1); ys.append(rets[j])
    bb = float("nan")
    if len(xs) > 30:
        mx, my = statistics.mean(xs), statistics.mean(ys); v = sum((x - mx) ** 2 for x in xs)
        bb = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / v if v else float("nan")
    chk = sum(n * t["_h_" + (hk or "none")] for t, n, bt in taken)
    if abs(chk - pnl[-1]) > 1e-6 * nav + 1:
        print(f"  WARN {hk or 'none'} NAV ${nav/1e6:g}M {lev:g}x: daily marks end ${pnl[-1]:,.0f} vs trades at cover ${chk:,.0f}", flush=True)
    return {"n": len(taken), "pct_yr": pnl[-1] / nav / yrs * 100, "usd_yr": pnl[-1] / yrs,
            "sh0": f(0), "sh4": f(0.04), "so4": (ann - 0.04) / (dn * math.sqrt(252)) if dn else float("nan"),
            "dd": dd * 100, "msh4": fm(0.04), "vol": sd * math.sqrt(252) * 100, "bb": bb,
            "peak_s": max(sum(n for t, n, bt in taken if t["d0"] <= d < t["d1"]) for d in days) / nav,
            "peak_g": max(sum(n * (1 + bt) for t, n, bt in taken if t["d0"] <= d < t["d1"]) for d in days) / nav}


def stage_report(a):
    etfs = a.etfs.split(",")
    pxs = {}
    for t in set(etfs) | {"SPY"}:
        p = f"{a.dir}/etf/{t}.json"
        if not os.path.exists(p):
            print(f"no {p}: run the etf stage first"); return
        pxs[t] = Px(json.load(open(p))["closes"])
    rows = T.load(a.dir, a.min_usd)
    trs = SH.paths(rows, a.entry_bar, a.cost)
    if not trs:
        print("no trades"); return
    byk = {(r["t"], r["date"]): r for r in rows}
    variants = [("none", None, None)]
    for e in etfs:
        variants += [(f"{e} b1", f"b1_{e}", e), (f"{e} bT", f"bT_{e}", e)]
    for t in trs:
        r = byk[(t["t"], t["date"])]
        t["_h_none"] = T.net(t, a.borrow)
        for e in etfs:
            px = pxs[e]; e0, e1 = px.at(t["d0"]), px.at(t["d1"])
            t[f"b1_{e}"] = 1.0
            t[f"bT_{e}"] = trailing_beta(r, a.entry_bar, px, a.beta_max)
            for lbl, hk, _ in variants[1:]:
                if hk.endswith("_" + e):
                    t["_h_" + hk] = (t["_h_none"] + t[hk] * (e1 / e0 - 1 - a.hcost / 100)) if e0 and e1 else float("nan")
            t[f"er_{e}"] = (e1 / e0 - 1) if e0 and e1 else float("nan")
    lo, hi = min(t["d0"] for t in trs), max(t["d1"] for t in trs)
    days = sorted({b[0] for r in rows for b in r["bars"] if lo <= b[0] <= hi})
    L = [f"IPO SHORT BOOK + MARKET HEDGE: deal >= ${a.min_usd:g}M, short bar {a.entry_bar} close, 6m exit, no stop, borrow "
         f"{a.borrow:g}%/yr, cost {a.cost}%, hedge cost {a.hcost}% (ETF adjusted closes), beta T = IPO bars 1..{a.entry_bar} "
         f"vs ETF, clipped 0..{a.beta_max:g}; room = {'short + hedge' if a.gross_room else 'short leg only'} <= L x NAV",
         f"trades {len(trs)}, {lo} .. {hi}, {len(days)} trading days", "",
         "PER TRADE (net, %): hedge         n    mean  median   win   95% range         P(mean>0)  mean beta  mean ETF ret"]
    for lbl, hk, e in variants:
        key = "_h_" + (hk or "none")
        ok = [t for t in trs if t[key] == t[key]]
        for t in ok:
            t["_x"] = t[key] * 100
        c = T.conf(ok, "_x")
        xs = [t["_x"] for t in ok]
        mb = statistics.mean(t[hk] for t in ok) if hk else 0.0
        er = statistics.mean(t[f"er_{e}"] for t in ok if t[f"er_{e}"] == t[f"er_{e}"]) * 100 if e else float("nan")
        L.append(f"                   {lbl:<9} {len(ok):>4} {statistics.mean(xs):+6.1f}  {statistics.median(xs):+6.1f}  "
                 f"{sum(x > 0 for x in xs) / len(xs) * 100:3.0f}%  [{c['lo95']:+5.1f}, {c['hi95']:+5.1f}]     {c['pgt0']:.2f}"
                 f"       {mb:4.2f}       {'' if e is None else f'{er:+5.1f}%'}")
    bts = [t[f"bT_{etfs[0]}"] for t in trs]
    L.append(f"  trailing beta vs {etfs[0]}: median {statistics.median(bts):.2f}, "
             f"share at 0 {sum(b == 0 for b in bts) / len(bts) * 100:.0f}%, at cap {sum(b >= a.beta_max for b in bts) / len(bts) * 100:.0f}%")
    L += ["", "BOOK (daily mark-to-market):",
          "  hedge       NAV   lev   tk   %/yr      $/yr    vol  Sharpe rf0/rf4  Sortino rf4  maxDD  mSharpe rf4  peak short/gross  beta SPY"]
    for lbl, hk, e in variants:
        for nav in (float(x) for x in a.navs.split(",")):
            for lev in (float(x) for x in a.levs.split(",")):
                s = run(trs, days, nav, lev, a.size, a.adv_pct, a.borrow, a.cost, hk, pxs.get(e), a.hcost, a.gross_room, pxs["SPY"])
                L.append(f"  {lbl:<9} ${nav/1e6:>4g}M {lev:>4g}x {s['n']:>4} {s['pct_yr']:+6.1f}% ${s['usd_yr']/1e6:6.2f}M "
                         f"{s['vol']:5.1f}%   {s['sh0']:5.2f} / {s['sh4']:5.2f}     {s['so4']:5.2f}   {s['dd']:+5.0f}%     {s['msh4']:5.2f}"
                         f"       {s['peak_s']:.2f}x / {s['peak_g']:.2f}x    {s['bb']:+5.2f}")
        L.append("")
    txt = "\n".join(L); print(txt)
    out = f"{a.dir}/hedge.txt"; tmp = out + ".tmp"
    open(tmp, "w").write(txt + "\n"); os.replace(tmp, out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("stage", choices=["etf", "report"])
    ap.add_argument("--dir", default=os.path.expanduser("~/ipo"))
    ap.add_argument("--etfs", default=",".join(ETFS))
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--min-usd", type=float, default=500)
    ap.add_argument("--entry-bar", type=int, default=62)
    ap.add_argument("--borrow", type=float, default=5)
    ap.add_argument("--cost", type=float, default=0.3)
    ap.add_argument("--hcost", type=float, default=0.02)
    ap.add_argument("--beta-max", type=float, default=3.0)
    ap.add_argument("--size", type=float, default=10)
    ap.add_argument("--adv-pct", type=float, default=2.0)
    ap.add_argument("--navs", default="1e6,10e6")
    ap.add_argument("--levs", default="1,1.5,2")
    ap.add_argument("--gross-room", action="store_true")
    a = ap.parse_args()
    stage_etf(a) if a.stage == "etf" else stage_report(a)


if __name__ == "__main__":
    main()
