"""Part 2b: exchanges without a published listing time: first daily candle of each market (Coinbase USD/USDC,
Upbit KRW, KuCoin USDT). Checkpointed to cex/catalog_b.json."""
from s1env import CA, ALL, EXTRA, wanted, SCAN_START
import httpx, json, time, datetime as dt
c = httpx.Client(timeout=30, verify=CA, follow_redirects=True)
try: out = json.load(open("cex/catalog_b.json"))
except Exception: out = {}
def get(url, params=None):
    for a in range(5):
        try:
            r = c.get(url, params=params)
            if r.status_code == 429: time.sleep(2 * (a + 1)); continue
            return r.json() if r.status_code == 200 else None
        except Exception: time.sleep(2)
    return None
def iso(ts): return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
START = SCAN_START  # 2024-01-01 by default (S1_SINCE moves it back): anything trading before then is an old listing
# Coinbase: daily candles in 300-day windows from START forward; first non-empty = listing day
for p in get("https://api.exchange.coinbase.com/products") or []:
    if p["quote_currency"] not in ("USD", "USDC") or f"coinbase:{p['id']}" in out: continue
    first = None
    t = START
    while t < time.time() and first is None:
        d = get(f"https://api.exchange.coinbase.com/products/{p['id']}/candles",
                {"granularity": 86400, "start": iso(t), "end": iso(t + 299 * 86400)}); time.sleep(0.15)
        d = [x for x in d or [] if isinstance(x, list) and len(x) > 5 and x[5] > 0]  # 12-14: traded candles only
        if d: first = min(x[0] for x in d)
        t += 299 * 86400
    out[f"coinbase:{p['id']}"] = {"exchange": "coinbase", "base": p["base_currency"], "quote": p["quote_currency"],
                                  "symbol": p["id"], "first_day": first, "status": p.get("status")}
    if len(out) % 50 == 0: json.dump(out, open("cex/catalog_b.json", "w")); print("coinbase", len(out), flush=True)
json.dump(out, open("cex/catalog_b.json", "w"))
# Upbit KRW: page daily candles backwards (200 per call) until the start of history
for m in get("https://api.upbit.com/v1/market/all") or []:
    if not m["market"].startswith("KRW-") or f"upbit:{m['market']}" in out: continue
    to, first = None, None
    for _ in range(max(6, int((time.time() - START) / 86400 / 200) + 2)):  # 12-13: deep enough to reach START
        d = get("https://api.upbit.com/v1/candles/days", {"market": m["market"], "count": 200, **({"to": to} if to else {})})
        time.sleep(0.12)
        if not d: break
        first = d[-1]["candle_date_time_utc"]
        if len(d) < 200: break
        to = first.replace("T", " ")
    ts = dt.datetime.strptime(first, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp() if first else None
    out[f"upbit:{m['market']}"] = {"exchange": "upbit", "base": m["market"][4:], "quote": "KRW", "symbol": m["market"],
                                   "first_day": ts, "complete": True}
    if len(out) % 50 == 0: json.dump(out, open("cex/catalog_b.json", "w")); print("upbit", len(out), flush=True)
json.dump(out, open("cex/catalog_b.json", "w"))
# Extra listing venues (S1_EXTRA_VENUES, expansion run only; adapters in xvenues.py), one thread per venue (each
# its own host). Spot venues -> this file (first daily candle, or the exact listing time where the venue publishes
# one); perp-listing sources -> cex/catalog_perps.json rows like catalog_all (market "perp", exact launch times).
# Per-venue checkpoints in cex/catalog_x/<venue>.json, so a rerun resumes.
if EXTRA:
    import os
    from concurrent.futures import ThreadPoolExecutor
    from xvenues import REGISTRY, quote_ok
    os.makedirs("cex/catalog_x", exist_ok=True)

    def run_venue(name):
        v = REGISTRY.get(name)
        if v is None: return name, {}, [], "unknown venue"
        path = f"cex/catalog_x/{name}.json"
        try: st = json.load(open(path))
        except Exception: st = {"spot": {}, "perp": [], "done": False}
        if st.get("done"): return name, st["spot"], st["perp"], "cached"
        mk = [m for m in v.markets() if m.get("symbol") and m.get("base")]
        if not mk: return name, st["spot"], st["perp"], "no markets"
        for n, m in enumerate(mk):
            if v.kind == "perp":
                if m.get("listed_ts"):
                    st["perp"].append({"exchange": name, "market": "perp", "base": m["base"].upper(), "quote": m.get("quote"),
                                       "symbol": m["symbol"], "listed_ts": int(float(m["listed_ts"])), "status": "current"})
                continue
            key = f"{name}:{m['symbol']}"
            if key in st["spot"] or not quote_ok(m.get("quote")): continue
            ts = m.get("listed_ts") or v.first_day(m["symbol"])
            st["spot"][key] = {"exchange": name, "base": m["base"].upper(), "quote": (m.get("quote") or "").upper(), "symbol": m["symbol"],
                               "first_day": ts, "precise": bool(m.get("listed_ts")) or v.precise}
            if n % 50 == 0:
                json.dump(st, open(path, "w")); print(name, n, len(mk), flush=True)
        st["done"] = True; json.dump(st, open(path, "w"))
        return name, st["spot"], st["perp"], f"{len(mk)} markets"

    perps = []
    with ThreadPoolExecutor(max_workers=12) as ex:
        for name, spot, prow, msg in ex.map(run_venue, EXTRA):
            out.update(spot); perps += prow
            print(f"venue {name}: {msg}, spot rows {len(spot)}, perp rows {len(prow)}", flush=True)
    json.dump(out, open("cex/catalog_b.json", "w")); json.dump(perps, open("cex/catalog_perps.json", "w"))
print("done", len(out), flush=True)
