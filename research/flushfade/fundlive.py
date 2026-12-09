"""Live funding-settlement recorder (12-09, Jerome: fundxv 'looks pretty good' -> check the fills live). NEVER TRADES.

Watches every USDT perp with 24h turnover >= --min-turn on Bybit, Binance, OKX, Bitget, Gate, MEXC and Hyperliquid
(HL settles hourly on the hour; its 1m history was too short to backtest, so this is how HL gets measured). When the
predicted funding |f| >= --thr (%) and the next settlement T is within --lead minutes, the settlement is scheduled
and the real order book is read at T + OFFSETS seconds (-900 .. +3600). Each read stores best bid/ask, depth within
0.5% and the buy/sell VWAP at $2k/$10k/$30k (book walk = real impact). After T+3600 the paid funding and the 1m
bars T-16m..T+61m are fetched, so `report` shows live P&L next to the bar-open P&L that fundxv.py used.

  python fundlive.py probe --dir /tmp/fl     # per venue: perps, candidates now (|f| >= thr), one book + VWAPs
  nohup python -u fundlive.py run --dir /tmp/fl --hours 168 > /tmp/fl/live.log 2>&1 &
  python fundlive.py report --dir /tmp/fl    # any time

Trades priced in report (payers' direction d = -sign(f); fade = -d):
  FADE  enter at the T+k s read (k = 1, 2, 5, 10, 30), exit at T+60/120/300/900 s; sell legs at bid VWAP, buy legs
        at ask VWAP, + 2 x venue taker fee.
  RUN   with d from the T-900 s read (taken only if it landed by T-840), closed at T+k, + paid |f|.
  BOTH  RUN -15m -> T+k then FADE T+k -> T+120 s (4 fees).
  RUN/BOTH also from the T-300/-60/-10/-5/-3 s reads (later entries; a read must land by T-240/-30/-1/-1/-0.5 s);
  DRIFT -15m->-1m = price move only over the part of the run a 1-minute entry skips.
  BAR   the same cells from 1m bar opens (fundxv method: T bar open = entry) with the T-5 s read's half spread.
Log: DIR/live.jsonl, one line per book read ({"k": "snap"}) and per finished settlement ({"k": "done"}).
"""
import argparse
import heapq
import itertools
import json
import os
import statistics as stt
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import fundxv  # noqa: E402  (universe / funding history / bars adapters, fees)

VENUES = ["bybit", "binance", "okx", "bitget", "gate", "mexc", "hl"]
ACCOUNTS = ["bybit", "gate", "mexc", "okx", "hl", "bitget"]  # Jerome 12-09: tradable perps (no Binance for now)
OFFSETS = [-900, -300, -60, -10, -5, -3, 1, 2, 5, 10, 30, 60, 120, 300, 900, 3600]
# RUN/BOTH entry reads: (seconds before T, label, latest acceptable landing in seconds before T)
RUN_LEADS = [(900, "-15m", 840), (300, "-5m", 240), (60, "-1m", 30), (10, "-10s", 1), (5, "-5s", 1), (3, "-3s", 0.5)]
SIZES = [2000, 10000, 30000]
ENTS = [1, 2, 5, 10, 30]
EXTS = [60, 120, 300, 900]
UA = {"User-Agent": "Mozilla/5.0 (research)", "Content-Type": "application/json"}
WLOCK = threading.Lock()
DONE_DELAY = 120  # s after the last read before paid funding + bars are fetched


def get(url, timeout=10):
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"_http": e.code}
    except Exception as e:  # noqa: BLE001
        return {"_err": str(e)[:80]}


f_ = fundxv.f_


# ---------------- funding candidates: venue -> [(sym, f, T_seconds, turnover24)]
NEXT_TTL = 300     # s: max age of a cached per-coin next-funding time (interval changes, e.g. 8 h -> 1 h)


class Feed:
    def __init__(self):
        self.mult = {"okx": {}, "gate": {}, "mexc": {}}
        self.next_t = {}  # (venue, sym) -> T, for venues whose bulk ticker lacks the next time
        self.turn = {}

    def setup(self):
        j = get("https://www.okx.com/api/v5/public/instruments?instType=SWAP") or {}
        for r in j.get("data") or []:
            if r.get("settleCcy") == "USDT":
                self.mult["okx"][r["instId"]] = f_(r.get("ctVal"))
        j = get("https://api.gateio.ws/api/v4/futures/usdt/contracts")
        self.gate_c = {}
        for r in j if isinstance(j, list) else []:
            self.mult["gate"][r["name"]] = f_(r.get("quanto_multiplier")) or 1.0
            self.gate_c[r["name"]] = r
        j = get("https://contract.mexc.com/api/v1/contract/detail") or {}
        for r in j.get("data") or []:
            self.mult["mexc"][r["symbol"]] = f_(r.get("contractSize"))
        return {k: len(v) for k, v in self.mult.items()}

    def bybit(self):
        j = get("https://api.bybit.com/v5/market/tickers?category=linear") or {}
        return [(r["symbol"], f_(r.get("fundingRate")), int(f_(r.get("nextFundingTime"))) // 1000, f_(r.get("turnover24h")))
                for r in (j.get("result") or {}).get("list") or [] if r["symbol"].endswith("USDT")]

    def binance(self):
        if not self.turn.get("binance") or time.time() - self.turn["binance"][0] > 600:
            j = get("https://fapi.binance.com/fapi/v1/ticker/24hr")
            self.turn["binance"] = (time.time(), {r["symbol"]: f_(r.get("quoteVolume")) for r in j if isinstance(r, dict)}
                                    if isinstance(j, list) else {})
        tv = self.turn["binance"][1]
        j = get("https://fapi.binance.com/fapi/v1/premiumIndex")
        return [(r["symbol"], f_(r.get("lastFundingRate")), int(f_(r.get("nextFundingTime"))) // 1000, tv.get(r["symbol"], 0))
                for r in j if isinstance(r, dict) and r.get("symbol", "").endswith("USDT")] if isinstance(j, list) else []

    def gate(self):
        j = get("https://api.gateio.ws/api/v4/futures/usdt/tickers")
        if time.time() - getattr(self, "_gate_c_t", 0) > 1800:
            c = get("https://api.gateio.ws/api/v4/futures/usdt/contracts")
            if isinstance(c, list):
                self.gate_c = {r["name"]: r for r in c}
            self._gate_c_t = time.time()
        out = []
        for r in j if isinstance(j, list) else []:
            c = self.gate_c.get(r["contract"]) or {}
            nt = int(f_(c.get("funding_next_apply")))
            iv = int(f_(c.get("funding_interval"))) or 28800
            while nt and nt < time.time() - 5:  # contracts list cached: roll forward
                nt += iv
            out.append((r["contract"], f_(r.get("funding_rate")), nt,
                        f_(r.get("volume_24h_quote") or r.get("volume_24h_settle"))))
        return out

    def okx(self, a):
        j = get("https://www.okx.com/api/v5/market/tickers?instType=SWAP") or {}
        out = []
        for r in j.get("data") or []:
            s = r["instId"]
            if not s.endswith("-USDT-SWAP"):
                continue
            tv = f_(r.get("volCcy24h")) * f_(r.get("last"))
            if tv < a.min_turn:
                continue
            fr = get(f"https://www.okx.com/api/v5/public/funding-rate?instId={s}") or {}
            d = (fr.get("data") or [{}])[0]
            out.append((s, f_(d.get("fundingRate")), int(f_(d.get("fundingTime"))) // 1000, tv))
            time.sleep(0.22)  # OKX funding-rate: 10 req / 2 s
        return out

    def _lazy_next(self, v, rows, a, fn):
        """(sym, f, next settlement, turnover) for coins near the bar; the next time is read per coin (Bitget,
        MEXC) and cached for at most NEXT_TTL s, so a change of funding interval is picked up."""
        out = []
        for s, f, tv in rows:
            if tv < a.min_turn or abs(f) * 100 < thr_for(v, a) * 0.8:
                continue
            nt = self.next_t.get((v, s), 0)
            self.next_at = getattr(self, "next_at", {})
            # 12-09: re-read every NEXT_TTL s, not only once the cached time has passed. Bitget moved IOTX from
            # 8 h to 1 h funding; a process that cached 00:00 at 16:00 never saw the 17:00..23:00 settlements.
            if nt < time.time() - 5 or time.time() - self.next_at.get((v, s), 0) > NEXT_TTL:
                self.next_at[(v, s)] = time.time()
                nt = 0
                for wait in (0.3, 0.8, 0):       # 12-09: a rate-limited/empty reply dropped the coin silently
                    try:
                        nt = fn(s)
                    except Exception:  # noqa: BLE001
                        nt = 0
                    if nt > 0 or not wait:
                        break
                    time.sleep(wait)
                if nt <= 0:
                    self.next_miss = getattr(self, "next_miss", {})
                    self.next_miss.setdefault(v, []).append(s)
                self.next_t[(v, s)] = nt
                time.sleep(0.1)
            out.append((s, f, nt, tv))
        return out

    def bitget(self, a):
        j = get("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES") or {}
        rows = [(r["symbol"], f_(r.get("fundingRate")), f_(r.get("usdtVolume") or r.get("quoteVolume")))
                for r in j.get("data") or []]

        def nxt(s):
            d = get(f"https://api.bitget.com/api/v2/mix/market/current-fund-rate?symbol={s}&productType=USDT-FUTURES") or {}
            x = (d.get("data") or [{}])[0]
            return int(f_(x.get("nextUpdate") or x.get("nextFundingTime"))) // 1000
        return self._lazy_next("bitget", rows, a, nxt)

    def mexc(self, a):
        j = get("https://contract.mexc.com/api/v1/contract/ticker") or {}
        rows = [(r["symbol"], f_(r.get("fundingRate")), f_(r.get("amount24"))) for r in j.get("data") or []
                if r.get("symbol", "").endswith("_USDT")]

        def nxt(s):
            d = get(f"https://contract.mexc.com/api/v1/contract/funding_rate/{s}") or {}
            return int(f_((d.get("data") or {}).get("nextSettleTime"))) // 1000
        return self._lazy_next("mexc", rows, a, nxt)

    def hl(self):
        try:
            req = urllib.request.Request("https://api.hyperliquid.xyz/info", data=json.dumps({"type": "metaAndAssetCtxs"}).encode(),
                                         headers=UA)
            with urllib.request.urlopen(req, timeout=10) as r:
                j = json.loads(r.read().decode())
        except Exception:  # noqa: BLE001
            return []
        if not isinstance(j, list) or len(j) < 2:
            return []
        nt = (int(time.time()) // 3600 + 1) * 3600  # Hyperliquid funding settles every hour on the hour
        return [(u["name"], f_(c.get("funding")), nt, f_(c.get("dayNtlVlm"))) for u, c in zip(j[0]["universe"], j[1])]

    def candidates(self, v, a):
        rows = {"bybit": self.bybit, "binance": self.binance, "gate": self.gate, "hl": self.hl}[v]() \
            if v in ("bybit", "binance", "gate", "hl") \
            else getattr(self, v)(a)
        self.last_n = getattr(self, "last_n", {})
        self.last_n[v] = len(rows)
        return [r for r in rows if r[3] >= a.min_turn and abs(r[1]) * 100 >= thr_for(v, a) and r[2] > 0]

    # ---------------- books -> (bids, asks) as [(price, usd)] best first, native price units
    def book(self, v, s):
        if v == "bybit":
            r = (get(f"https://api.bybit.com/v5/market/orderbook?category=linear&symbol={s}&limit=200") or {}).get("result") or {}
            b, a_ = r.get("b"), r.get("a")
            cv = lambda x: [(f_(p), f_(p) * f_(q)) for p, q in x]
        elif v == "binance":
            r = get(f"https://fapi.binance.com/fapi/v1/depth?symbol={s}&limit=100") or {}
            b, a_ = r.get("bids"), r.get("asks")
            cv = lambda x: [(f_(p), f_(p) * f_(q)) for p, q in x]
        elif v == "okx":
            r = ((get(f"https://www.okx.com/api/v5/market/books?instId={s}&sz=400") or {}).get("data") or [{}])[0]
            m = self.mult["okx"].get(s, 0)
            b, a_ = r.get("bids"), r.get("asks")
            cv = lambda x: [(f_(y[0]), f_(y[0]) * f_(y[1]) * m) for y in x]
        elif v == "bitget":
            r = (get(f"https://api.bitget.com/api/v2/mix/market/merge-depth?symbol={s}&productType=usdt-futures&limit=max")
                 or {}).get("data") or {}
            b, a_ = r.get("bids"), r.get("asks")
            cv = lambda x: [(f_(p), f_(p) * f_(q)) for p, q in x]
        elif v == "gate":
            r = get(f"https://api.gateio.ws/api/v4/futures/usdt/order_book?contract={s}&limit=100") or {}
            m = self.mult["gate"].get(s, 1.0)
            b, a_ = r.get("bids"), r.get("asks")
            cv = lambda x: [(f_(y["p"]), f_(y["p"]) * f_(y["s"]) * m) for y in x]
        elif v == "hl":
            try:
                req = urllib.request.Request("https://api.hyperliquid.xyz/info",
                                             data=json.dumps({"type": "l2Book", "coin": s}).encode(), headers=UA)
                with urllib.request.urlopen(req, timeout=10) as rr:
                    lv = json.loads(rr.read().decode()).get("levels") or [[], []]
            except Exception:  # noqa: BLE001
                lv = [[], []]
            b, a_ = (lv[0], lv[1]) if len(lv) == 2 else (None, None)
            cv = lambda x: [(f_(y["px"]), f_(y["px"]) * f_(y["sz"])) for y in x]
        else:  # mexc
            r = (get(f"https://contract.mexc.com/api/v1/contract/depth/{s}?limit=100") or {}).get("data") or {}
            m = self.mult["mexc"].get(s, 0)
            b, a_ = r.get("bids"), r.get("asks")
            cv = lambda x: [(f_(y[0]), f_(y[0]) * f_(y[1]) * m) for y in x]
        if not b or not a_:
            return None
        return cv(b), cv(a_)


def thr_for(v, a):
    """per-venue |f| bar in % (--venue-thr hl=0.1); else --thr."""
    for kv in (getattr(a, "venue_thr", "") or "").split(","):
        if "=" in kv and kv.split("=")[0].strip() == v:
            return float(kv.split("=")[1])
    return a.thr


def vwap(levels, usd):
    """levels [(price, usd)] best first -> VWAP for usd (None if the book is too short)."""
    got = qty = 0.0
    for p, u in levels:
        take = min(u, usd - got)
        if take <= 0 or p <= 0:
            break
        qty += take / p
        got += take
    return got / qty if qty and got >= usd * 0.999 else None


def snap_of(bk):
    b, a = bk
    mid = (b[0][0] + a[0][0]) / 2
    return {"bid": b[0][0], "ask": a[0][0], "mid": mid,
            "d_bid": round(sum(u for p, u in b if p >= mid * 0.995)), "d_ask": round(sum(u for p, u in a if p <= mid * 1.005)),
            "sell": {str(z): vwap(b, z) for z in SIZES}, "buy": {str(z): vwap(a, z) for z in SIZES}}


def emit(path, rec):
    with WLOCK, open(path, "a") as fh:
        fh.write(json.dumps(rec, separators=(",", ":")) + "\n")


# ---------------- probe
def cmd_probe(a):
    F = Feed()
    print("setup:", F.setup(), flush=True)
    for v in a.venues.split(","):
        try:
            c = sorted(F.candidates(v, a), key=lambda r: -abs(r[1]))
            print(f"{v}: {F.last_n.get(v, 0)} perps read, {len(c)} candidates |f| >= {thr_for(v, a)}% "
                  f"(turnover >= ${a.min_turn/1e6:.0f}M)", flush=True)
            for s, f, T, tv in c[:4]:
                print(f"   {s:<18} f {f*100:+.3f}%  T {time.strftime('%m-%d %H:%M', time.gmtime(T))} UTC "
                      f"(in {(T - time.time())/60:5.0f} min)  turn ${tv/1e6:.1f}M", flush=True)
            sym = c[0][0] if c else {"bybit": "BTCUSDT", "binance": "BTCUSDT", "okx": "BTC-USDT-SWAP",
                                     "bitget": "BTCUSDT", "gate": "BTC_USDT", "mexc": "BTC_USDT", "hl": "BTC"}[v]
            t0 = time.time()
            bk = F.book(v, sym)
            if not bk:
                print(f"   book {sym}: EMPTY", flush=True)
                continue
            s = snap_of(bk)
            print(f"   book {sym}: bid {s['bid']:g} ask {s['ask']:g} depth0.5% ${s['d_bid']:,}/${s['d_ask']:,} "
                  f"buy$10k {s['buy']['10000']} ({(time.time()-t0)*1000:.0f} ms)", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"{v}: ERROR {e}", flush=True)
    print("probe done", flush=True)


# ---------------- run
def cmd_run(a):
    os.makedirs(a.dir, exist_ok=True)
    path = os.path.join(a.dir, "live.jsonl")
    F = Feed()
    print("setup:", F.setup(), flush=True)
    end = time.time() + a.hours * 3600
    heap, hlock, seq = [], threading.Lock(), itertools.count()
    events = {}  # id -> dict
    pool = ThreadPoolExecutor(max_workers=24)
    venues = a.venues.split(",")

    def schedule(v, s, f, T):
        eid = f"{v}|{s}|{T}"
        if eid in events:
            events[eid]["f_pred"] = f
            return
        events[eid] = {"v": v, "sym": s, "T": T, "f_pred": f, "found": time.time()}
        print(f"{time.strftime('%H:%M:%S')} schedule {eid} f {f*100:+.3f}% in {(T-time.time())/60:.1f} min", flush=True)
        with hlock:
            for o in OFFSETS:
                heapq.heappush(heap, (max(T + o, time.time()), next(seq), eid, o))
            heapq.heappush(heap, (T + max(OFFSETS) + DONE_DELAY, next(seq), eid, "done"))

    def refresher(v):
        while time.time() < end:
            t0 = time.time()
            try:
                for s, f, T, tv in F.candidates(v, a):
                    if 0 < T - time.time() <= a.lead * 60:
                        schedule(v, s, f, T)
            except Exception as e:  # noqa: BLE001
                print(f"{v} refresh error {e}", flush=True)
            time.sleep(max(5.0, a.every - (time.time() - t0)))

    def do_snap(eid, o):
        e = events.get(eid)
        if not e:
            return
        t0 = time.time()
        bk = F.book(e["v"], e["sym"])
        t1 = time.time()
        rec = {"k": "snap", "id": eid, "o": o, "t": round((t0 + t1) / 2, 3), "lat": round(t1 - t0, 3)}
        if bk:
            rec.update(snap_of(bk))
        else:
            rec["err"] = 1
        emit(path, rec)

    def do_done(eid):
        e = events.pop(eid)
        A = fundxv.ADAPT[e["v"]]()
        if e["v"] == "gate":
            A.qm = F.mult["gate"]
        T = e["T"]
        paid = None
        try:
            for t, f in A.funding(e["sym"], T - 3600):
                if abs(t - T) <= 120:
                    paid = f
        except Exception:  # noqa: BLE001
            pass
        bars = []
        try:
            bars = [[t, o] for t, o, _ in A.bars(e["sym"], T - 16 * 60, T + 61 * 60)]
        except Exception:  # noqa: BLE001
            pass
        emit(path, {"k": "done", "id": eid, "v": e["v"], "sym": e["sym"], "base": fundxv.base_of(e["v"], e["sym"]), "T": T,
                    "f_pred": e["f_pred"], "f_paid": paid, "found_s": round(T - e["found"]), "bars": bars})
        print(f"{time.strftime('%H:%M:%S')} done {eid} paid {paid} bars {len(bars)}", flush=True)

    for v in venues:
        threading.Thread(target=refresher, args=(v,), daemon=True).start()
    last_beat = 0
    while time.time() < end or events:
        now = time.time()
        due = []
        with hlock:
            while heap and heap[0][0] <= now:
                due.append(heapq.heappop(heap))
        for _, _, eid, o in due:
            if eid not in events:
                continue
            pool.submit(do_done, eid) if o == "done" else pool.submit(do_snap, eid, o)
        if now - last_beat > 600:
            print(f"{time.strftime('%m-%d %H:%M:%S')} beat: {len(events)} settlements open, queue {len(heap)}", flush=True)
            last_beat = now
        if time.time() >= end and not heap:
            break
        time.sleep(0.05)
    pool.shutdown(wait=True)
    print("run done", flush=True)


# ---------------- report
def load(path):
    snaps, done = {}, {}
    for ln in open(path):
        try:
            r = json.loads(ln)
        except ValueError:
            continue
        if r.get("k") == "snap" and not r.get("err"):
            snaps.setdefault(r["id"], {})[r["o"]] = r
        elif r.get("k") == "done":
            done[r["id"]] = r
    return snaps, done


def price(sn, side, size):
    """side +1 = we buy (ask VWAP), -1 = we sell (bid VWAP)."""
    if not sn:
        return None
    return (sn["buy"] if side > 0 else sn["sell"]).get(str(size))


def live_cells(e, S, size):
    """-> {cell: net} for one settlement from its book reads."""
    f = e["f_paid"] if e["f_paid"] is not None else e["f_pred"]
    d = -1 if f > 0 else 1
    fee = fundxv.FEES[e["v"]]
    out = {}
    for k in ENTS:
        pk_in = price(S.get(k), -d, size)  # fade opens against d
        pk_run_out = price(S.get(k), -d, size)  # RUN (with d) closes by trading against d: same side
        for x in EXTS:
            px_ = price(S.get(x), d, size)
            if pk_in and px_:
                out[f"FADE +{k}s->+{x}s"] = -d * (px_ / pk_in - 1) - 2 * fee
        for lead, lab, late in RUN_LEADS:
            r0 = S.get(-lead)
            if not (r0 and r0["t"] <= e["T"] - late):
                continue
            pa = price(r0, d, size)
            pb = price(S.get(120), d, size)
            if pa and pk_run_out:
                run = d * (pk_run_out / pa - 1) + abs(f) - 2 * fee
                out[f"RUN {lab}->+{k}s"] = run
                if pb and pk_in:
                    out[f"BOTH {lab}->+{k}s->+120s"] = run - d * (pb / pk_in - 1) - 2 * fee
    # price-only drift of the part of the run a later entry skips (no funding, no fees): -15m -> -1m
    ra, rb = S.get(-900), S.get(-60)
    if ra and rb and ra["t"] <= e["T"] - 840 and rb["t"] <= e["T"] - 30:
        pa, pb = price(ra, d, size), price(rb, -d, size)
        if pa and pb:
            out["DRIFT -15m->-1m (no f, no fee)"] = d * (pb / pa - 1)
    return out


def bar_cells(e, S):
    f = e["f_paid"] if e["f_paid"] is not None else e["f_pred"]
    d = -1 if f > 0 else 1
    op = {int(t): o for t, o in e.get("bars") or []}
    T = e["T"] - e["T"] % 60
    sn = S.get(-5) or S.get(1)
    hs = max(0.0003, (sn["ask"] - sn["bid"]) / (2 * sn["mid"])) if sn else 0.0003
    c = fundxv.FEES[e["v"]] + hs
    p0, p1, p2, pa = op.get(T), op.get(T + 60), op.get(T + 120), op.get(T - 900)
    out = {}
    if p0 and p1:
        out["BAR FADE T->+1m"] = -d * (p1 / p0 - 1) - 2 * c
    if p0 and p2:
        out["BAR FADE T->+2m"] = -d * (p2 / p0 - 1) - 2 * c
        if pa:
            out["BAR BOTH -15m->T->+2m"] = d * (p0 / pa - 1) + abs(f) - 2 * c - d * (p2 / p0 - 1) - 2 * c
    return out


def cmd_report(a):
    snaps, done = load(os.path.join(a.dir, "live.jsonl"))
    if not done:
        print(f"no finished settlements yet ({len(snaps)} with book reads)")
        return
    ts = [e["T"] for e in done.values()]
    days = max((max(ts) - min(ts)) / 86400, 1 / 3)
    print(f"LIVE FUNDING RECORDER: {len(done)} settlements done ({len(snaps)} with reads), "
          f"{time.strftime('%m-%d %H:%M', time.gmtime(min(ts)))} .. {time.strftime('%m-%d %H:%M', time.gmtime(max(ts)))} UTC, "
          f"{days:.2f} d")
    lat = [r["lat"] for S in snaps.values() for r in S.values()]
    if lat:
        print(f"book read latency median {stt.median(lat)*1000:.0f} ms, p90 {sorted(lat)[int(len(lat)*0.9)]*1000:.0f} ms")
    lag = [r["t"] - (done[i]["T"] + 1) for i, S in snaps.items() if i in done for o, r in S.items() if o == 1]
    if lag:
        print(f"T+1 s read landed at T+{stt.median(lag)+1:.2f} s median")
    for o in (-10, -5, -3):   # late-entry risk: a read (stand-in for a taker order) sent at T+o that lands at/after T
        ls = [r["t"] - done[i]["T"] for i, S in snaps.items() if i in done for oo, r in S.items() if oo == o]
        if ls:
            ls.sort()
            print(f"T{o} s read: landed T{stt.median(ls):+.2f} s median, p90 T{ls[int(len(ls)*0.9)]:+.2f} s, "
                  f"after T-1 s {sum(1 for x in ls if x > -1)/len(ls)*100:.1f}%, at/after T {sum(1 for x in ls if x >= 0)/len(ls)*100:.1f}% (n {len(ls)})")
    paidc = [e for e in done.values() if e["f_paid"] is not None]
    if paidc:
        drop = sum(1 for e in paidc if abs(e["f_paid"]) * 100 < thr_for(e["v"], a))
        print(f"paid funding known {len(paidc)}/{len(done)}; predicted >= thr but paid < thr: {drop}")
    fx = lambda e: abs(e["f_paid"] if e["f_paid"] is not None else e["f_pred"]) * 100
    sets = [(VENUES, "all venues"), (ACCOUNTS, "your accounts (" + ",".join(ACCOUNTS) + ")")]
    low = sorted({v for v in VENUES if thr_for(v, a) < a.thr})
    for grp in (a.thr, 1.0, "low"):
        if grp == "low":  # venues recorded below the main bar (e.g. Hyperliquid hourly): their own rows only
            if not low:
                continue
            evs = [e for e in done.values() if e["v"] in low and thr_for(e["v"], a) <= fx(e) < a.thr]
            grp_lab = f"{min(thr_for(v, a) for v in low):g}..<{a.thr:g}"
            gsets = [(low, "measure-only venues below the main bar (" + ",".join(low) + ")")]
        else:
            evs = [e for e in done.values() if fx(e) >= grp]
            gsets, grp_lab = sets, grp
        for vs, name in gsets:
            sub = [e for e in evs if e["v"] in vs]
            if not sub:
                continue
            print(f"\n=== |f| >= {grp_lab}% {name}: {len(sub)} settlements ({len(sub)/days:.1f}/d) ===")
            rows = {}
            for e in sub:
                S = snaps.get(e["id"], {})
                for size in SIZES:
                    for cell, net in live_cells(e, S, size).items():
                        rows.setdefault((cell, size), []).append((net, e))
                for cell, net in bar_cells(e, S).items():
                    rows.setdefault((cell, 10000), []).append((net, e))
            order = sorted(rows, key=lambda k: (k[0].startswith("BAR"), k[0].split()[0], k[0], k[1]))
            for cell, size in order:
                v = [x for x, _ in rows[(cell, size)]]
                if cell.split(" ")[1].split("->")[0] in ("-5m", "-1m", "-10s", "-5s", "-3s") and "->+1s" not in cell:
                    continue  # later entries: only the +1 s flip/close rows
                if size != 10000 and not cell.startswith(("FADE +1s->+60", "FADE +1s->+120", "BOTH -15m->+1s", "BOTH -1m->+1s", "RUN -1m->+1s", "BOTH -10s->+1s", "RUN -10s->+1s",
                                                        "BOTH -5s->+1s", "BOTH -3s->+1s", "RUN -3s->+1s", "DRIFT")):
                    continue
                print(f"  {cell:<30} ${size//1000:>2}k n {len(v):4d} mean {stt.mean(v)*100:+6.2f}% med "
                      f"{sorted(v)[len(v)//2]*100:+6.2f}% win {sum(1 for x in v if x > 0)/len(v)*100:3.0f}% "
                      f"$ {sum(v)*size/days:8,.0f}/d")
            for cell in ("FADE +1s->+120s", "BOTH -15m->+1s->+120s", "BOTH -1m->+1s->+120s", "BAR FADE T->+2m", "BAR BOTH -15m->T->+2m"):
                rr = rows.get((cell, 10000)) or []
                by = {}
                for x, e in rr:
                    by[e["base"]] = by.get(e["base"], 0.0) + x
                if len(by) < 4:
                    continue
                top3 = sorted(by, key=lambda b: -by[b])[:3]
                ex = [x for x, e in rr if e["base"] not in top3]
                loo = min((stt.mean([x for x, e in rr if e["base"] != b]), b) for b in by)
                print(f"    {cell} without top-3 ({','.join(top3)}): n {len(ex)} mean {stt.mean(ex)*100:+.2f}% "
                      f"win {sum(1 for x in ex if x > 0)/len(ex)*100:.0f}% $ {sum(ex)*10000/days:,.0f}/d; "
                      f"leave-one-coin-out worst {loo[0]*100:+.2f}% (no {loo[1]})")
    print("\n=== per settlement (|f| >= thr, $10k): FADE +1s->+120s live vs BAR FADE T->+2m ===")
    for e in sorted(done.values(), key=lambda e: e["T"])[-40:]:
        S = snaps.get(e["id"], {})
        lc, bc = live_cells(e, S, 10000), bar_cells(e, S)
        lv, bv = lc.get("FADE +1s->+120s"), bc.get("BAR FADE T->+2m")
        f = e["f_paid"] if e["f_paid"] is not None else e["f_pred"]
        print(f"  {time.strftime('%m-%d %H:%M', time.gmtime(e['T']))} {e['v']:<7} {e['sym']:<16} f {f*100:+.2f}% "
              f"live {'   n/a' if lv is None else f'{lv*100:+6.2f}%'} bar {'   n/a' if bv is None else f'{bv*100:+6.2f}%'}")


def cmd_stop(a):
    """SIGTERM every other `fundlive.py run` process (helpers have no ps/pkill)."""
    import signal
    me, n = os.getpid(), 0
    for p in os.listdir("/proc"):
        if not p.isdigit() or int(p) == me:
            continue
        try:
            argv = open(f"/proc/{p}/cmdline", "rb").read().split(b"\0")
        except OSError:
            continue
        if any(x.endswith(b"fundlive.py") for x in argv) and b"run" in argv:
            os.kill(int(p), signal.SIGTERM)
            print(f"stopped pid {p}")
            n += 1
    print(f"{n} recorder process(es) stopped")


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["probe", "run", "report", "stop"])
    p.add_argument("--dir", default="/tmp/fl")
    p.add_argument("--venues", default=",".join(VENUES))
    p.add_argument("--thr", type=float, default=0.5, help="|funding| %% to record")
    p.add_argument("--venue-thr", default="hl=0.1", help="per-venue |f|%% bars, e.g. hl=0.1 (HL settles hourly)")
    p.add_argument("--min-turn", type=float, default=2e6)
    p.add_argument("--lead", type=float, default=20, help="schedule a settlement this many minutes ahead")
    p.add_argument("--every", type=float, default=60, help="seconds between funding refreshes per venue")
    p.add_argument("--hours", type=float, default=168)
    a = p.parse_args(argv)
    {"probe": cmd_probe, "run": cmd_run, "report": cmd_report, "stop": cmd_stop}[a.cmd](a)


if __name__ == "__main__":
    main()
