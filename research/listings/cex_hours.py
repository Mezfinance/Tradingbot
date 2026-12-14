"""Exact listing hour for Coinbase / Upbit events (catalog_b only had the first day): earliest hourly candle within
the first two days. Rewrites those events' ts in cex/events.json and drops their old price paths."""
from s1env import CA, ALL, EXTRA, wanted
if EXTRA: from xvenues import REGISTRY
else: REGISTRY = {}
import httpx, json, time, datetime as dt
c = httpx.Client(timeout=30, verify=CA, follow_redirects=True)
def get(url, params=None):
    for a in range(5):
        try:
            r = c.get(url, params=params)
            if r.status_code == 429: time.sleep(2 * (a + 1)); continue
            return r.json() if r.status_code == 200 else None
        except Exception: time.sleep(2)
def iso(ts): return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
ev = json.load(open("cex/events.json")); px = json.load(open("cex/prices.json"))
# 12-06: one thread per venue (each venue still asked one call at a time), progress lines, and a checkpoint
# (cex/hours_ckpt.json: event key -> first hourly candle ts or null) so a restart skips work already done.
import os, threading
from concurrent.futures import ThreadPoolExecutor
CK = "cex/hours_ckpt.json"
ck = json.load(open(CK)) if os.path.exists(CK) else {}
lock = threading.Lock()


def key(e): return f"{e['kind']}:{e['exchange']}:{e['base']}:{int(e['ts'])}"


def first_hour(e):
    day = e["ts"]
    if e["exchange"] in REGISTRY and e["exchange"] not in ("coinbase", "upbit"):
        return REGISTRY[e["exchange"]].hour_of(e["symbol"], day)
    if e["exchange"] == "coinbase":
        d = get(f"https://api.exchange.coinbase.com/products/{e['symbol']}/candles", {"granularity": 3600, "start": iso(day - 86400), "end": iso(day + 2 * 86400)})
        # 12-14: traded candles only, and never the window start itself (the 4-year run booked every Coinbase listing
        # at 00:00 the day before its real launch: PEPE 11-12 00:00 vs the real 11-13 16:00)
        first = min((x[0] for x in (d if isinstance(d, list) else []) if isinstance(x, list) and len(x) > 5 and x[5] > 0), default=None)
        if first is not None and first <= day - 86400: first = None
    else:  # upbit
        d = get("https://api.upbit.com/v1/candles/minutes/60", {"market": e["symbol"], "count": 72, "to": iso(day + 2 * 86400).replace("T", " ").replace("Z", "")})
        first = min((dt.datetime.strptime(x["candle_date_time_utc"], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp() for x in (d if isinstance(d, list) else [])), default=None)
    time.sleep(0.15)
    return first


todo = {}
for e in ev:
    if e.get("hour_fixed"): continue
    if e["exchange"] not in ("coinbase", "upbit") and e["exchange"] not in REGISTRY: continue
    todo.setdefault(e["exchange"], []).append(e)
print("events needing an hour:", {k: len(v) for k, v in sorted(todo.items(), key=lambda kv: -len(kv[1]))},
      "already in checkpoint:", len(ck), flush=True)


def run(ex):
    n = 0
    for e in todo[ex]:
        k = key(e)
        if k in ck: continue
        try: f = first_hour(e)
        except Exception as err:  # noqa: BLE001
            f = None; print(f"{ex} {e['symbol']} error {type(err).__name__}: {str(err)[:100]}", flush=True)
        with lock:
            ck[k] = f; n += 1
            if len(ck) % 200 == 0: json.dump(ck, open(CK + ".tmp", "w")); os.replace(CK + ".tmp", CK)
        if n % 100 == 0: print(f"{ex} {n}/{len(todo[ex])}", flush=True)
    print(f"{ex} finished {len(todo[ex])}", flush=True)


with ThreadPoolExecutor(max_workers=16) as pool:
    list(pool.map(run, sorted(todo, key=lambda x: -len(todo[x]))))
json.dump(ck, open(CK, "w"))

done = 0
for ex, es in todo.items():
    for e in es:
        k = key(e); first = ck.get(k)
        if first:
            px.pop(k, None); e["ts"] = float(first); e["hour_fixed"] = True; done += 1
        else:  # 12-14: also Coinbase/Upbit (they used to keep the day's 00:00 as the entry, hours before the real launch)
            e["day_only"] = True   # no hourly history at the listing (e.g. HTX older than ~83 days): s1_trades skips it
json.dump(ev, open("cex/events.json", "w")); json.dump(px, open("cex/prices.json", "w"))
print("fixed", done)
cb = [e for es in todo.values() for e in es if e["exchange"] == "coinbase"]
hrs = sorted({time.gmtime(e["ts"]).tm_hour for e in cb if e.get("hour_fixed")})
print("coinbase events:", len(cb), "hour fixed:", sum(bool(e.get("hour_fixed")) for e in cb), "day only:", sum(bool(e.get("day_only")) for e in cb), "entry hours UTC:", hrs)
