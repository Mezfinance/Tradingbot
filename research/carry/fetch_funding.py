"""Funding-carry study, step 1: funding history of every USDT perp on Bybit, Binance and Gate, plus which bases have
a spot market (needed for the hedge leg) and which Bybit spot-margin coins can be borrowed now. Read only, public
endpoints. Run on shortbook-paper (the sandbox can't reach the exchanges). Resumable: a (venue, symbol) already
finished is skipped. Usage: python fetch_funding.py [DAYS=365] [DB=/data/carry/carry.db]"""
import json, os, sqlite3, sys, time, urllib.request
from urllib.parse import urlencode

DAYS = int(sys.argv[1]) if len(sys.argv) > 1 else 365
DBP = sys.argv[2] if len(sys.argv) > 2 else "/data/carry/carry.db"
os.makedirs(os.path.dirname(DBP), exist_ok=True)
T0 = int(time.time() - DAYS * 86400)
db = sqlite3.connect(DBP, isolation_level=None)
db.executescript("""
CREATE TABLE IF NOT EXISTS funding (venue TEXT, base TEXT, symbol TEXT, ts INTEGER, rate REAL, PRIMARY KEY (venue, symbol, ts));
CREATE TABLE IF NOT EXISTS done (venue TEXT, symbol TEXT, n INTEGER, ts REAL, PRIMARY KEY (venue, symbol));
CREATE TABLE IF NOT EXISTS perps (venue TEXT, base TEXT, symbol TEXT, mult REAL, launch_ts REAL, PRIMARY KEY (venue, symbol));
CREATE TABLE IF NOT EXISTS spot (venue TEXT, base TEXT, symbol TEXT, PRIMARY KEY (venue, base));
CREATE TABLE IF NOT EXISTS borrowable (venue TEXT, base TEXT, data TEXT, ts REAL, PRIMARY KEY (venue, base));
""")
LAST = {}
def get(url, params=None, pace=0.12):
    host = url.split("/")[2]
    for a in range(5):
        w = LAST.get(host, 0) + pace - time.time()
        if w > 0: time.sleep(w)
        LAST[host] = time.time()
        try:
            req = urllib.request.Request(url + ("?" + urlencode(params) if params else ""), headers={"User-Agent": "carry/0.1"})
            return json.load(urllib.request.urlopen(req, timeout=25))
        except urllib.error.HTTPError as e:
            if e.code in (418, 429) or e.code >= 500: time.sleep(min(60, 5 * 2 ** a)); continue
            return None
        except Exception:
            time.sleep(2 * 2 ** a)
    return None
def norm(b):
    for p in ("1000000", "100000", "10000", "1000", "1M"):
        if b.startswith(p) and len(b) > len(p) + 1: return b[len(p):], float(p.replace("M", "000000"))
    return b, 1.0

# ---------- instrument lists
def perps_bybit():
    out, cur = [], None
    while True:
        d = get("https://api.bybit.com/v5/market/instruments-info", {"category": "linear", "limit": 1000, **({"cursor": cur} if cur else {})})
        r = (d or {}).get("result") or {}
        for s in r.get("list") or []:
            if s.get("contractType") == "LinearPerpetual" and s.get("quoteCoin") == "USDT" and s.get("status") == "Trading":
                b, m = norm(s["baseCoin"]); out.append((b, s["symbol"], m, float(s.get("launchTime") or 0) / 1000))
        cur = r.get("nextPageCursor")
        if not cur: return out
def perps_binance():
    d = get("https://fapi.binance.com/fapi/v1/exchangeInfo") or {}
    out = []
    for s in d.get("symbols", []):
        if s.get("contractType") == "PERPETUAL" and s.get("quoteAsset") == "USDT" and s.get("status") == "TRADING":
            b, m = norm(s["baseAsset"]); out.append((b, s["symbol"], m, (s.get("onboardDate") or 0) / 1000))
    return out
def perps_gate():
    d = get("https://api.gateio.ws/api/v4/futures/usdt/contracts") or []
    out = []
    for s in d:
        if s.get("in_delisting"): continue
        b, m = norm(s["name"].replace("_USDT", "")); out.append((b, s["name"], m, float(s.get("create_time") or 0)))
    return out
def spot_lists():
    rows = []
    d = get("https://api.bybit.com/v5/market/instruments-info", {"category": "spot", "limit": 1000}) or {}
    rows += [("bybit", s["baseCoin"], s["symbol"]) for s in ((d.get("result") or {}).get("list") or []) if s.get("quoteCoin") == "USDT" and s.get("status") == "Trading"]
    d = get("https://api.binance.com/api/v3/exchangeInfo", {"permissions": "SPOT"}) or {}
    rows += [("binance", s["baseAsset"], s["symbol"]) for s in d.get("symbols", []) if s.get("quoteAsset") == "USDT" and s.get("status") == "TRADING"]
    d = get("https://api.gateio.ws/api/v4/spot/currency_pairs") or []
    rows += [("gate", s["base"], s["id"]) for s in d if s.get("quote") == "USDT" and s.get("trade_status") == "tradable"]
    return rows

# ---------- funding history
def f_bybit(sym):
    out, end = [], int(time.time() * 1000)
    while end > T0 * 1000:
        d = get("https://api.bybit.com/v5/market/funding/history", {"category": "linear", "symbol": sym, "startTime": T0 * 1000, "endTime": end, "limit": 200})
        rows = ((d or {}).get("result") or {}).get("list") or []
        if not rows: break
        out += [(int(x["fundingRateTimestamp"]) // 1000, float(x["fundingRate"])) for x in rows]
        end = min(int(x["fundingRateTimestamp"]) for x in rows) - 1
        if len(rows) < 200: break
    return out
def f_binance(sym):
    out, st = [], T0 * 1000
    while True:
        d = get("https://fapi.binance.com/fapi/v1/fundingRate", {"symbol": sym, "startTime": st, "limit": 1000}, pace=0.7)
        if not isinstance(d, list) or not d: break
        out += [(int(x["fundingTime"]) // 1000, float(x["fundingRate"])) for x in d]
        st = int(d[-1]["fundingTime"]) + 1
        if len(d) < 1000: break
    return out
def f_gate(sym):
    out, to = [], int(time.time())
    while to > T0:
        d = get("https://api.gateio.ws/api/v4/futures/usdt/funding_rate", {"contract": sym, "from": T0, "to": to, "limit": 1000}, pace=0.11)
        if not isinstance(d, list) or not d: break
        out += [(int(x["t"]), float(x["r"])) for x in d]
        to = min(int(x["t"]) for x in d) - 1
        if len(d) < 1000: break
    return out

VEN = {"bybit": (perps_bybit, f_bybit), "binance": (perps_binance, f_binance), "gate": (perps_gate, f_gate)}
print(time.strftime("%H:%M:%S"), f"start: {DAYS} days, db {DBP}", flush=True)
sp = spot_lists()
db.executemany("INSERT OR REPLACE INTO spot VALUES (?,?,?)", sp)
print("spot USDT markets:", {v: sum(1 for r in sp if r[0] == v) for v in ("bybit", "binance", "gate")}, flush=True)
d = get("https://api.bybit.com/v5/spot-margin-trade/data") or {}
vip = ((d.get("result") or {}).get("vipCoinList") or [])
coins = vip[0].get("list", []) if vip else []
db.executemany("INSERT OR REPLACE INTO borrowable VALUES ('bybit',?,?,?)", [(c.get("currency"), json.dumps(c), time.time()) for c in coins if c.get("borrowable")])
print("bybit spot-margin borrowable coins now:", sum(1 for c in coins if c.get("borrowable")), flush=True)
for v, (lst, fh) in VEN.items():
    ps = lst() or []
    db.executemany("INSERT OR REPLACE INTO perps VALUES (?,?,?,?,?)", [(v, b, s, m, lt) for b, s, m, lt in ps])
    done = {r[0] for r in db.execute("SELECT symbol FROM done WHERE venue=?", (v,))}
    todo = [p for p in ps if p[1] not in done]
    print(time.strftime("%H:%M:%S"), f"{v}: {len(ps)} perps, {len(todo)} to fetch", flush=True)
    for i, (b, s, m, lt) in enumerate(todo):
        rows = fh(s)
        db.execute("BEGIN")
        db.executemany("INSERT OR REPLACE INTO funding VALUES (?,?,?,?,?)", [(v, b, s, t, r) for t, r in rows])
        db.execute("INSERT OR REPLACE INTO done VALUES (?,?,?,?)", (v, s, len(rows), time.time()))
        db.execute("COMMIT")
        if i % 50 == 0: print(time.strftime("%H:%M:%S"), f"  {v} {i}/{len(todo)} {s}: {len(rows)} settlements", flush=True)
print(time.strftime("%H:%M:%S"), "DONE", dict(db.execute("SELECT venue, COUNT(*) FROM funding GROUP BY venue").fetchall()), flush=True)
