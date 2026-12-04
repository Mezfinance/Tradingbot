"""Long BTC futures grid (Bybit-style) vs spot DCA, run through past cycles from the same drawdown point as now.

Jerome, 12-04: BTC is ~61% off its $128k top at ~$49.5k; thesis bottom ~$38.5k (a 70% drop). Plan: a 2x long
futures grid, range ~$35k-$75k, stop ~$32k, run through the up-cycle. This replays that plan through the 2018-21 and
2022-25 cycles, starting each one where BTC first closed 61% below its prior top, and compares it with weekly spot DCA
and DCA with a dip boost, in USD and in BTC.

Stdlib only. Inputs:
  --prices CSV   hourly OHLC, columns ts,open,high,low,close (ts = unix seconds UTC)
  --funding CSV  optional, columns ts,rate (8-hourly perp funding, e.g. 0.0001 = 0.01%); before its first row and
                 for missing prints the constant --funding-rate is used. Long pays rate * notional.

Grid model (Bybit futures grid, long mode): N arithmetic intervals between L and U; unit i buys at lv[i] and sells at
lv[i+1]; qty per unit q = investment * leverage / sum(lv[0..N-1]). At start the bot market-buys every unit whose
buy level is at or above the price (the sells above the price need inventory), so most of the position is bought at
the start price when it sits low in the range. Below L the grid buys nothing more; above U it holds nothing.
Fills are simulated on hourly bars along O->L->H->C (down bar O->H->L->C), so at most one round trip per unit per bar
leg (conservative). Liquidation: equity <= maintenance margin (0.5% of notional); isolated, so the bot's margin is
lost. Stop: everything sold at the stop price minus slippage; the bot then sits in USDT.

Step-up rules (Jerome 12-04: move the range up once the up-cycle is confirmed, so the bot doesn't sell out on a
breakout). The bot is closed (held units sold at market) and reopened with all its equity, same leverage, on a range
at the same multiples of the new price as the original (and the stop moves up with it). Triggers, checked on daily
closes, at most once per --cooldown days, only upward:
  static  never
  exit    daily close above U (price has left the top of the range)
  ma200   daily close above the 200-day MA and in the top third of the range
  high3m  daily close at a new 90-day closing high and in the top third of the range
"""
import argparse, bisect, csv, datetime as dt, math, sys

MM = 0.005


def ts_of(d):
    return int(dt.datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp())


def day(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d")


def load_prices(path):
    rows = []
    with open(path) as f:
        for r in csv.DictReader(f):
            rows.append((int(float(r["ts"])), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])))
    rows.sort()
    return rows


def load_funding(path):
    out = {}
    if path:
        with open(path) as f:
            for r in csv.DictReader(f):
                t = int(float(r["ts"]))
                if t > 1e11:
                    t //= 1000
                out[t - t % 3600] = float(r["rate"])
    return out


def daily_closes(rows):
    d = {}
    for t, o, h, l, c in rows:
        d[day(t)] = c
    days = sorted(d)
    return days, [d[k] for k in days]


class Grid:
    def __init__(self, I, lev, L, U, N, s, stop, fees):
        self.I, self.lev, self.L, self.U, self.N, self.stop = I, lev, L, U, N, stop
        self.maker, self.taker, self.slip = fees
        self.lv = [L + (U - L) * i / N for i in range(N + 1)]
        self.q = I * lev / sum(self.lv[:N])
        self.held = [False] * N
        self.cost = [0.0] * N
        self.R = 0.0          # realised: grid profit, fees, funding
        self.grid_pnl = 0.0
        self.fees = 0.0
        self.funding = 0.0
        self.trips = 0
        px = s * (1 + self.slip)
        for i in range(N):
            if self.lv[i] >= s:
                self.held[i] = True
                self.cost[i] = px
                fee = self.q * px * self.taker
                self.R -= fee
                self.fees += fee
        self.Q = self.q * sum(self.held)
        self.C = sum(self.cost[i] * self.q for i in range(N) if self.held[i])
        self.dead = None      # 'stop' / 'liq' / 'rerange'
        self.final = None

    def equity(self, p):
        if self.final is not None:
            return self.final
        return self.I + self.R + self.Q * p - self.C

    def liq_price(self):
        if self.Q <= 0:
            return 0.0
        return max(0.0, (self.C - self.I - self.R) / (self.Q * (1 - MM)))

    def liq_full(self):
        """Liquidation price once every unit below is filled (price at or under L)."""
        Q = self.q * self.N
        C = self.C + sum(self.q * self.lv[i] for i in range(self.N) if not self.held[i])
        return max(0.0, (C - self.I - self.R) / (Q * (1 - MM)))

    def _buy(self, i):
        self.held[i] = True
        self.cost[i] = self.lv[i]
        fee = self.q * self.lv[i] * self.maker
        self.R -= fee
        self.fees += fee
        self.Q += self.q
        self.C += self.q * self.lv[i]

    def _sell(self, i, px, fee_rate):
        pnl = self.q * (px - self.cost[i])
        fee = self.q * px * fee_rate
        self.R += pnl - fee
        self.grid_pnl += pnl
        self.fees += fee
        self.Q -= self.q
        self.C -= self.q * self.cost[i]
        self.held[i] = False
        self.cost[i] = 0.0

    def close_all(self, px, why):
        px = px * (1 - self.slip)
        for i in range(self.N):
            if self.held[i]:
                self._sell(i, px, self.taker)
        self.Q, self.C = 0.0, 0.0
        self.dead = why
        self.final = max(0.0, self.I + self.R)

    def move(self, a, b):
        """Price path segment a -> b. Returns event or None."""
        if self.dead:
            return None
        lv = self.lv
        if b < a:
            lo = b
            if self.stop and b <= self.stop:
                lo = self.stop
            # buys at levels in [lo, a)
            j = bisect.bisect_left(lv, lo)
            k = bisect.bisect_left(lv, a)
            for i in range(k - 1, j - 1, -1):
                if i < self.N and not self.held[i]:
                    lp = self.liq_price()
                    if lp >= lv[i]:
                        break
                    self._buy(i)
            lp = self.liq_price()
            if lp >= b and (not self.stop or lp > self.stop):
                self.dead = "liq"
                self.final = 0.0
                return "liq"
            if self.stop and b <= self.stop:
                self.close_all(self.stop, "stop")
                return "stop"
        elif b > a:
            j = bisect.bisect_right(lv, a)
            k = bisect.bisect_right(lv, b)
            for m in range(j, k):
                i = m - 1
                if 0 <= i < self.N and self.held[i]:
                    self._sell(i, lv[m], self.maker)
                    self.trips += 1
        return None

    def fund(self, px, rate):
        if self.dead or self.Q <= 0:
            return
        c = self.Q * px * rate
        self.R -= c
        self.funding += c


def run_grid(rows, i0, i1, spec, lev, N, rule, fund, fund_default, fees, cooldown, dclose, plan):
    """spec: (L, U, stop) multiples of the start price (stop may be None); plan: the same multiples of today's plan,
    used for every re-range and restart. rule 'X+r': after a stop, reopen with what is left on the first daily close
    above the 200-day MA (the stop shouldn't end the run for good in an up-cycle)."""
    mL, mU, mS = spec
    restart = rule.endswith("+r")
    rule = rule[:-2] if restart else rule
    pL, pU, pS = plan
    if mS is None:
        pS = None
    s = rows[i0][1]
    I = 10000.0
    g = Grid(I, lev, s * mL, s * mU, N, s, s * mS if mS else None, fees)
    ev = []
    first = dict(start=day(rows[i0][0]), px=s, L=g.L, U=g.U, stop=g.stop, liq_start=g.liq_price(), liq_full=g.liq_full())
    ev.append(("open", day(rows[i0][0]), round(s), round(g.L), round(g.U), round(g.liq_full())))
    tot = dict(grid=0.0, fees=0.0, funding=0.0, trips=0)
    last_rr = -1e18
    days, closes = dclose
    dix = {d: k for k, d in enumerate(days)}
    curve = []
    min_margin = None   # smallest distance (as % of price) between price and liquidation while open
    for n in range(i0, i1):
        t, o, h, l, c = rows[n]
        if t % 28800 == 0:
            g.fund(o, fund.get(t, fund_default))
        pts = [o, l, h, c] if c >= o else [o, h, l, c]
        for a, b in zip(pts, pts[1:]):
            e = g.move(a, b)
            if e:
                ev.append((e, day(t), round(b if e == "liq" else g.stop)))
        if not g.dead and g.Q > 0:
            lp = g.liq_price()
            mg = (l - lp) / l
            if min_margin is None or mg < min_margin[0]:
                min_margin = (mg, day(t), round(lp), round(l))
        if g.dead == "stop" and restart and (t + 3600) % 86400 == 0:
            k = dix.get(day(t))
            if k is not None and k >= 200 and c > sum(closes[k - 199:k + 1]) / 200:
                for kk in tot:
                    tot[kk] += getattr(g, "grid_pnl" if kk == "grid" else kk)
                g = Grid(g.final, lev, c * pL, c * pU, N, c, c * pS if pS else None, fees)
                last_rr = t
                ev.append(("restart", day(t), round(c), round(g.L), round(g.U), round(g.liq_full())))
        # daily step-up check at the last bar of a UTC day
        if not g.dead and rule != "static" and (t + 3600) % 86400 == 0:
            k = dix.get(day(t))
            if k is not None:
                top3 = c >= g.L + 2 * (g.U - g.L) / 3
                if rule == "exit":
                    trig = c > g.U
                elif rule == "ma200":
                    trig = k >= 200 and c > sum(closes[k - 199:k + 1]) / 200 and top3
                elif rule == "high3m":
                    trig = k >= 90 and c >= max(closes[k - 90:k]) and top3
                else:
                    raise SystemExit("unknown rule " + rule)
                if trig and t - last_rr >= cooldown * 86400 and c * pL > g.L:
                    g.close_all(c, "rerange")
                    for kk in tot:
                        tot[kk] += getattr(g, "grid_pnl" if kk == "grid" else kk)
                    g = Grid(g.final, lev, c * pL, c * pU, N, c, c * pS if pS else None, fees)
                    last_rr = t
                    ev.append(("step", day(t), round(c), round(g.L), round(g.U), round(g.liq_full())))
        curve.append((t, g.equity(c), c))
    for kk in tot:
        tot[kk] += getattr(g, "grid_pnl" if kk == "grid" else kk)
    return curve, ev, tot, first, min_margin, g


def run_dca(rows, i0, i1, weeks, boost, fee=0.001):
    """Weekly spot buys from a $10k pot. boost: extra buy of one base amount on a daily close >= 10% under the
    30-day closing high, at most once per 7 days; the dip version's base is pot/(weeks*1.3) and keeps buying weekly
    until the pot is spent, so both spend the same $10k."""
    pot = 10000.0
    base = pot / (weeks * (1.3 if boost else 1.0))
    btc = 0.0
    curve = []
    last_buy = -1e18
    last_boost = -1e18
    hist = []
    for n in range(i0, i1):
        t, o, h, l, c = rows[n]
        if (t + 3600) % 86400 == 0:
            hist.append(c)
            if t - last_buy >= 7 * 86400 - 3600 and pot > 1e-6:
                amt = min(base, pot)
                btc += amt * (1 - fee) / c
                pot -= amt
                last_buy = t
            if boost and pot > 1e-6 and len(hist) > 30 and c <= 0.9 * max(hist[-31:-1]) and t - last_boost >= 7 * 86400 - 3600:
                amt = min(base, pot)
                btc += amt * (1 - fee) / c
                pot -= amt
                last_boost = t
        curve.append((t, pot + btc * c, c))
    return curve


def at(curve, d):
    t = ts_of(d)
    for x in curve:
        if x[0] >= t:
            return x
    return curve[-1]


def summarize(curve):
    peak, mdd = 0, 0
    for _, e, _ in curve:
        peak = max(peak, e)
        if peak > 0:
            mdd = max(mdd, 1 - e / peak)
    return min(e for _, e, _ in curve), mdd


def first_close_below(rows, frac_of_top, top, after):
    t0 = ts_of(after)
    for n, r in enumerate(rows):
        if r[0] >= t0 and (r[0] + 3600) % 86400 == 0 and r[4] <= top * frac_of_top:
            return n + 1
    raise SystemExit("never reached")


CYCLES = {
    # name: (prior top, top date, bear low date window end, next top date)
    "2018": dict(top_after="2017-12-01", low_by="2019-03-01", next_top="2021-11-10"),
    "2022": dict(top_after="2021-11-01", low_by="2023-03-01", next_top="2025-10-06"),
}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--prices", required=True)
    ap.add_argument("--funding")
    ap.add_argument("--funding-rate", type=float, default=0.0001, help="per 8h when no print (0.0001 = 0.01%%)")
    ap.add_argument("--dd", type=float, default=1 - 49500 / 128000, help="start drawdown from prior top (0.613)")
    ap.add_argument("--range", default="35000,75000,32000", help="L,U,stop in today's dollars")
    ap.add_argument("--now", type=float, default=49500)
    ap.add_argument("--thesis-low", type=float, default=38500)
    ap.add_argument("--grids", type=int, default=80)
    ap.add_argument("--levs", default="1,2,3")
    ap.add_argument("--rules", default="static,static+r,exit,ma200,ma200+r,high3m")
    ap.add_argument("--nostop-rules", default="static,ma200")
    ap.add_argument("--cooldown", type=float, default=30)
    ap.add_argument("--maker", type=float, default=0.0002)
    ap.add_argument("--taker", type=float, default=0.00055)
    ap.add_argument("--slip", type=float, default=0.0005)
    ap.add_argument("--dca-weeks", type=int, default=104)
    ap.add_argument("--cycles", default="2018,2022")
    ap.add_argument("--events", action="store_true", help="print every open/step/stop/liq")
    ap.add_argument("--starts", default="dd,time", help="dd = first close --dd under the prior top; time = as many "
                    "days after the prior top as today is after the current top (from the price file)")
    a = ap.parse_args(argv)
    rows = load_prices(a.prices)
    fund = load_funding(a.funding)
    dclose = daily_closes(rows)
    L, U, S = (float(x) for x in a.range.split(","))
    fees = (a.maker, a.taker, a.slip)
    print(f"plan today: start ${a.now:,.0f}, range ${L:,.0f}-${U:,.0f}, stop ${S:,.0f}, thesis low ${a.thesis_low:,.0f}; "
          f"{a.grids} grids; start each cycle at a close {a.dd:.1%} under its prior top")
    print(f"funding: {'file ' + a.funding + f' ({len(fund)} prints), else ' if fund else ''}{a.funding_rate:.4%}/8h; "
          f"fees maker {a.maker:.3%} taker {a.taker:.3%} slip {a.slip:.2%}")
    cur = [r for r in rows if r[0] >= rows[-1][0] - 3 * 365 * 86400]
    cur_top = max(cur, key=lambda r: r[2])
    lag = rows[-1][0] - cur_top[0]
    print(f"current top in the price file: ${cur_top[2]:,.0f} on {day(cur_top[0])}, {lag / 86400:.0f} days ago; "
          f"last price ${rows[-1][4]:,.0f} ({rows[-1][4] / cur_top[2] - 1:+.0%})")
    for cy, mode in [(cy, m) for m in a.starts.split(",") for cy in a.cycles.split(",")]:
        c = CYCLES[cy]
        t_a, t_b = ts_of(c["top_after"]), ts_of(c["low_by"])
        seg = [r for r in rows if t_a <= r[0] < t_b]
        topr = max(seg, key=lambda r: r[2])
        lowr = min((r for r in seg if r[0] > topr[0]), key=lambda r: r[3])
        top, low = topr[2], lowr[3]
        if mode == "dd":
            i0 = first_close_below(rows, 1 - a.dd, top, day(topr[0]))
        else:
            i0 = bisect.bisect_left([r[0] for r in rows], topr[0] + lag)
            i0 += (-(rows[i0][0] + 3600) % 86400) // 3600 + 1   # first bar of the next UTC day
        i1 = bisect.bisect_left([r[0] for r in rows], ts_of(c["next_top"]) + 86400)
        s = rows[i0][1]
        print(f"\n=== cycle {cy}, start by {'drawdown' if mode == 'dd' else 'days since top'}: top ${top:,.0f} {day(topr[0])}; start {day(rows[i0][0])} at ${s:,.0f}; "
              f"low ${low:,.0f} {day(lowr[0])} ({low / s - 1:+.0%} from start, {low / top - 1:.0%} from top); "
              f"next top {c['next_top']} ${max(r[2] for r in rows[i0:i1]):,.0f}")
        lo2 = min(rows[i0:i1], key=lambda r: r[3])
        if lo2[0] != lowr[0]:
            print(f"  lowest after the start: ${lo2[3]:,.0f} {day(lo2[0])} ({lo2[3] / s - 1:+.0%}); 'low' columns are that day")
        checks = [("low", day(lo2[0])), ("+1y", day(rows[i0][0] + 365 * 86400)), ("+2y", day(rows[i0][0] + 730 * 86400)),
                  ("top", c["next_top"])]
        maps = {
            "same%": (L / a.now, U / a.now, S / a.now),
            "thesis": (L / a.thesis_low * low / s, U / a.thesis_low * low / s, S / a.thesis_low * low / s),
        }
        if mode != "dd":
            del maps["thesis"]
        print("  same% = range at the same multiples of the start price as today's plan (the cycle's own overshoot "
              "is then tested); thesis = range scaled so the cycle's real low lands where you expect $38.5k (hindsight, "
              "'if the bottom call is right')")
        hdr = f"  {'map':7}{'lev':>5} {'stop':5}{'rule':9}| {'liq@start':>10}{'liq@L':>9} {'min margin':>17} | " + \
              "".join(f"{k + ' $':>9}{k + ' BTC':>9}" for k, _ in checks) + f" | {'maxDD':>6} {'fund':>7} {'trade':>7} end"
        print(hdr)
        for b in (False, True):
            cv = run_dca(rows, i0, i1, a.dca_weeks, b)
            mn, mdd = summarize(cv)
            name = "DCA+dip" if b else "DCA"
            line = f"  {name:16}{'':11}| {'':10}{'':9} {'':17} | "
            for k, d in checks:
                x = at(cv, d)
                line += f"{x[1]:9,.0f}{x[1] / x[2]:9.4f}"
            print(line + f" | {mdd:6.0%}")
        x0 = rows[i0][1]
        line = f"  {'lump spot':16}{'':11}| {'':10}{'':9} {'':17} | "
        for k, d in checks:
            x = at([(r[0], 10000 / x0 * r[4], r[4]) for r in rows[i0:i1]], d)
            line += f"{x[1]:9,.0f}{x[1] / x[2]:9.4f}"
        print(line)
        for mname, (mL, mU, mS) in maps.items():
            for lev in [float(v) for v in a.levs.split(",")]:
                for use_stop in (True, False):
                    for rule in (a.rules if use_stop else a.nostop_rules).split(","):
                        spec = (mL, mU, mS if use_stop else None)
                        cv, ev, tot, first, mm, g = run_grid(rows, i0, i1, spec, lev, a.grids, rule, fund,
                                                             a.funding_rate, fees, a.cooldown, dclose,
                                                             (L / a.now, U / a.now, S / a.now))
                        mn, mdd = summarize(cv)
                        mtxt = f"{mm[0]:5.0%} {mm[1]}" if mm else "-"
                        line = (f"  {mname:7}{lev:4.0f}x {'stop' if use_stop else 'none':5}{rule:9}| "
                                f"{first['liq_start']:10,.0f}{first['liq_full']:9,.0f} {mtxt:>17} | ")
                        for k, d in checks:
                            xx = at(cv, d)
                            line += f"{xx[1]:9,.0f}{xx[1] / xx[2]:9.4f}"
                        endst = g.dead or "open"
                        nstep = sum(1 for e in ev if e[0] == "step")
                        line += f" | {mdd:6.0%} {-tot['funding']:7,.0f} {tot['grid']:7,.0f} {endst}" + (f" ({nstep} steps)" if nstep else "") + \
                            (f" ({sum(1 for e in ev if e[0] == 'restart')} restarts)" if rule.endswith("+r") else "")
                        print(line)
                        if a.events:
                            for e in ev:
                                print("      ", e)
        print("  range at start: " + "; ".join(f"{k} ${s * m[0]:,.0f}-${s * m[1]:,.0f} stop ${s * m[2]:,.0f}"
                                               for k, m in maps.items()))
    print("\nAll runs start with $10k. '$' = account value, 'BTC' = that value in BTC at the day's price. "
          "liq@start = liquidation price on day one; liq@L = once the grid is fully bought at the bottom of the range; "
          "min margin = closest the hourly low came to liquidation (% of price) while the bot was open. "
          "fund = funding paid; trade = realised trading P&L "
          "(grid round trips plus the loss on stops and re-ranges, before fees and funding). Re-ranges and restarts use "
          "today's plan shape: range 0.71x-1.52x of the price, stop 0.65x.")


if __name__ == "__main__":
    main()
