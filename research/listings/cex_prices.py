"""Part 3b: hourly closes around each event. A: the listing venue's own candles, t0 .. t0+7d.
B: a venue where the token already traded (binance > okx > gate > coinbase > bitget > upbit), t0-7d .. t0+7d.
Saved as {event_id: {"venue", "series": [[hours from t0, close], ...]}} in cex/prices.json (checkpointed)."""
from s1env import CA, ALL, EXTRA, wanted
import httpx, json, time, random, datetime as dt
c = httpx.Client(timeout=30, verify=CA, follow_redirects=True)
H = 3600
def get(url, params=None):
    for a in range(5):
        try:
            r = c.get(url, params=params)
            if r.status_code == 429: time.sleep(2 * (a + 1)); continue
            return r.json() if r.status_code == 200 else None
        except Exception: time.sleep(2)
    return None
def iso(ts): return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def binance(base, a, b):
    d = get("https://data-api.binance.vision/api/v3/klines", {"symbol": base + "USDT", "interval": "1h", "startTime": int(a * 1000), "endTime": int(b * 1000), "limit": 1000})
    return [(x[0] / 1000, float(x[4])) for x in d or []]
def okx(base, a, b):
    out, after = [], int(b * 1000)
    for _ in range(6):
        d = get("https://www.okx.com/api/v5/market/history-candles", {"instId": f"{base}-USDT", "bar": "1H", "after": after, "limit": 100})
        rows = (d or {}).get("data") or []
        if not rows: break
        out += [(int(x[0]) / 1000, float(x[4])) for x in rows]
        after = int(rows[-1][0])
        if after / 1000 <= a: break
        time.sleep(0.12)
    return [x for x in out if a <= x[0] <= b]
def gate(base, a, b):
    d = get("https://api.gateio.ws/api/v4/spot/candlesticks", {"currency_pair": f"{base}_USDT", "interval": "1h", "from": int(a), "to": int(b)})
    return [(int(x[0]), float(x[2])) for x in d or [] if isinstance(x, list)]
def coinbase(sym, a, b):
    out = []
    for s in range(int(a), int(b), 300 * H):
        d = get(f"https://api.exchange.coinbase.com/products/{sym}/candles", {"granularity": H, "start": iso(s), "end": iso(min(b, s + 299 * H))})
        out += [(x[0], float(x[4])) for x in d or []]; time.sleep(0.12)
    return out
def bitget(base, a, b):
    out, end = [], int(b * 1000)
    for _ in range(3):
        d = get("https://api.bitget.com/api/v2/spot/market/history-candles", {"symbol": base + "USDT", "granularity": "1h", "endTime": end, "limit": 200})
        rows = (d or {}).get("data") or []
        if not rows: break
        out += [(int(x[0]) / 1000, float(x[4])) for x in rows]
        end = min(int(x[0]) for x in rows) - 1
        if end / 1000 <= a: break
        time.sleep(0.12)
    return [x for x in out if a <= x[0] <= b]
def upbit(sym, a, b):
    out, to = [], b
    for _ in range(3):
        d = get("https://api.upbit.com/v1/candles/minutes/60", {"market": sym, "count": 200, "to": iso(to).replace("T", " ").replace("Z", "")})
        if not d: break
        out += [(dt.datetime.strptime(x["candle_date_time_utc"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp(), float(x["trade_price"])) for x in d]
        to = min(x[0] for x in out)
        if to <= a or len(d) < 200: break
        time.sleep(0.12)
    return [x for x in out if a <= x[0] <= b]
FETCH = {"binance": lambda e, a, b: binance(e["base"], a, b), "okx": lambda e, a, b: okx(e["base"], a, b),
         "gate": lambda e, a, b: gate(e["base"], a, b), "coinbase": lambda e, a, b: coinbase(e["symbol"], a, b),
         "bitget": lambda e, a, b: bitget(e["base"], a, b), "upbit": lambda e, a, b: upbit(e["symbol"], a, b)}
if EXTRA:  # expansion venues: A events read the listing venue's own 1h candles through its adapter
    from xvenues import REGISTRY
    for _n, _v in REGISTRY.items():
        FETCH.setdefault(_n, (lambda v: lambda e, a, b: v.candles(e["symbol"], "1h", a, b))(_v))
REF = ["binance", "okx", "gate", "bitget"]  # reference venues fetched by base ticker
if ALL:  # expansion run: B events whose only prior venues are KuCoin / Bybit spot can still be priced
    from xvenues import REGISTRY as _R
    FETCH["kucoin_ref"] = lambda e, a, b: _R["kucoin"].candles(e["base"] + "-USDT", "1h", a, b)
    FETCH["bybit_ref"] = lambda e, a, b: _R["bybit"].candles(e["base"] + "USDT", "1h", a, b)
    FETCH["mexc_ref"] = lambda e, a, b: _R["mexc"].candles(e["base"] + "USDT", "1h", a, b)
    REF = REF + ["kucoin_ref", "bybit_ref", "mexc_ref"]
events = json.load(open("cex/events.json"))
rng = random.Random(1)
bitget_a = [e for e in events if e["kind"] == "A" and e["exchange"] == "bitget"]
keep_bitget = {id(e) for e in rng.sample(bitget_a, min(400, len(bitget_a)))}
try: out = json.load(open("cex/prices.json"))
except Exception: out = {}
todo = [e for e in events if not (e["kind"] == "A" and e["exchange"] == "bitget")]  # bitget A sample already fetched
if ALL:  # fresh expansion run: price the 400-event Bitget A sample too
    todo += [e for e in events if id(e) in keep_bitget]
# 12-06: one thread per venue group (A = listing venue, B = first reference venue it would try; the big Binance
# group split into 4; since 12-06 11:20 UTC every group over 300), same per-event logic, checkpoint to cex/prices.json every 25 events, resumes on restart.
import threading
from concurrent.futures import ThreadPoolExecutor
lock = threading.Lock()


def price(e):
    t0 = e["ts"]
    if e["kind"] == "A":
        venue, a, b = e["exchange"], t0 - H, t0 + 7 * 86400 + H
        rows = FETCH[venue](e, a, b) if venue in FETCH else []
    else:
        rows, venue = [], None
        for v in [v for v in REF if v.replace("_ref", "") in e["prior_venues"]]:
            rows = FETCH[v](e, t0 - 7 * 86400 - H, t0 + 7 * 86400 + H)
            if len(rows) > 50: venue = v; break
    rows = sorted(set(rows))
    return {"venue": venue, "series": [[round((t - t0) / H, 2), p] for t, p in rows]}


def key(e): return f"{e['kind']}:{e['exchange']}:{e['base']}:{int(e['ts'])}"


groups = {}
for e in todo:
    if e.get("day_only") or key(e) in out: continue   # day_only: no listing hour known (s1_trades skips it too)
    if e["kind"] == "A": g = e["exchange"]
    else: g = next((v for v in REF if v.replace("_ref", "") in e["prior_venues"]), "none")
    groups.setdefault(g, []).append(e)
# any group over 300 events is split into 4 threads (12-06: the long single-venue tails set the run time)
for g in [g for g in groups if len(groups[g]) > 300]:
    es = groups.pop(g)
    for k in range(4): groups[f"{g}#{k}"] = es[k::4]
total = sum(len(v) for v in groups.values())
print("to price:", total, "already done:", len(out), "groups:", {g: len(v) for g, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))}, flush=True)
state = {"n": 0}


def run(g):
    for e in groups[g]:
        try: r = price(e)
        except Exception as err:  # noqa: BLE001
            print(f"{g} {e['base']} error {type(err).__name__}: {str(err)[:100]}", flush=True); continue
        with lock:
            out[key(e)] = r; state["n"] += 1
            if state["n"] % 25 == 0:
                json.dump(out, open("cex/prices.json.tmp", "w")); os.replace("cex/prices.json.tmp", "cex/prices.json")
                print(state["n"], total, flush=True)
    print(f"{g} finished {len(groups[g])}", flush=True)


import os
with ThreadPoolExecutor(max_workers=24) as pool:
    list(pool.map(run, sorted(groups, key=lambda g: -len(groups[g]))))
json.dump(out, open("cex/prices.json", "w")); print("done", len(out), flush=True)
