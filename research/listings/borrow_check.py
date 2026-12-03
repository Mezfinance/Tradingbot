"""Was a token borrowable for a spot margin short while the paper book held its perp short, and what did funding
cost? Read only; run on shortbook-paper (syd reaches Bybit/Binance). Usage: python borrow_check.py HAEDAL
Public endpoints, plus Bybit's interest-rate history signed with the live key if it is in env (a read)."""
import hashlib, hmac, json, os, sqlite3, sys, time, urllib.request
from urllib.parse import urlencode

B = (sys.argv[1] if len(sys.argv) > 1 else "HAEDAL").upper()
def get(url, headers=None):
    try:
        return json.load(urllib.request.urlopen(urllib.request.Request(url, headers=headers or {"User-Agent": "sb"}), timeout=20))
    except Exception as e:
        return {"_error": str(e)[:200]}
def day(t): return time.strftime("%Y-%m-%d %H:%M", time.gmtime(t))

db = sqlite3.connect("file:/data/shortbook.db?mode=ro", uri=True); db.row_factory = sqlite3.Row
p = db.execute("SELECT * FROM positions WHERE base=? ORDER BY id DESC LIMIT 1", (B,)).fetchone()
if not p:
    sys.exit(f"no {B} position")
t0, t1 = p["entry_ts"], p["exit_ts"] or min(time.time(), p["due_ts"])
print(f"{B} paper short on {p['venue']} {p['symbol']}: ${p['size_usd']:,.0f}, {day(t0)} -> {day(t1)} UTC, "
      f"status {p['status']}, funding booked ${p['funding_usd'] or 0:+,.0f}")
fr = db.execute("SELECT ts, rate, usd FROM funding WHERE position_id=? ORDER BY ts", (p["id"],)).fetchall()
if fr:
    print(f"  paper funding on {p['venue']}: {len(fr)} settlements, sum rate {sum(r['rate'] for r in fr)*100:+.2f}%, "
          f"min {min(r['rate'] for r in fr)*100:+.3f}%, max {max(r['rate'] for r in fr)*100:+.3f}% (negative = shorts pay)")

print("\n== spot margin / borrow")
d = get(f"https://api.bybit.com/v5/spot-margin-trade/data?coin={B}")
print("bybit now (unified spot margin):", json.dumps(d.get("result", d))[:400])
k, s = os.environ.get("BYBIT_API_KEY"), os.environ.get("BYBIT_API_SECRET")
if k and s:
    q = urlencode({"currency": B, "startTime": int(t0 * 1000), "endTime": int(min(t1, t0 + 29 * 86400) * 1000)})
    ts = str(int(time.time() * 1000))
    sig = hmac.new(s.encode(), (ts + k + "5000" + q).encode(), hashlib.sha256).hexdigest()
    d = get(f"https://api.bybit.com/v5/spot-margin-trade/interest-rate-history?{q}",
            {"X-BAPI-API-KEY": k, "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": "5000", "X-BAPI-SIGN": sig, "User-Agent": "sb"})
    rows = (d.get("result") or {}).get("list") or []
    if rows:
        r = [float(x["hourlyBorrowRate"]) for x in rows]
        print(f"bybit borrow history: {len(rows)} hours, hourly rate min {min(r)*100:.4f}% max {max(r)*100:.4f}% "
              f"mean {sum(r)/len(r)*100:.4f}% (~{sum(r)/len(r)*24*100:.2f}%/day)")
    else:
        print("bybit borrow history: none returned:", json.dumps(d)[:300])
d = get(f"https://api.gateio.ws/api/v4/margin/uni/currency_pairs/{B}_USDT")
print("gate now (isolated margin pair):", json.dumps(d)[:300])
d = get(f"https://api.gateio.ws/api/v4/earn/uni/currencies/{B}")
print("gate now (lending market):", json.dumps(d)[:300])
d = get(f"https://www.okx.com/api/v5/finance/savings/lending-rate-history?ccy={B}&after={int(t1*1000)}&before={int(t0*1000)}&limit=100")
rows = d.get("data") or []
if rows:
    r = [float(x["rate"]) for x in rows]
    print(f"okx lending rate history: {len(rows)} points, annual rate min {min(r)*100:.1f}% max {max(r)*100:.1f}%")
else:
    print("okx lending rate history: none:", json.dumps(d)[:200])

print("\n== perp funding over the same window (sum; negative = shorts paid)")
def show(name, rates):
    if rates:
        print(f"{name:8} {len(rates):3} settlements, sum {sum(rates)*100:+.2f}%, min {min(rates)*100:+.3f}%")
    else:
        print(f"{name:8} none")
d = get(f"https://api.bybit.com/v5/market/funding/history?category=linear&symbol={B}USDT&startTime={int(t0*1000)}&endTime={int(t1*1000)}&limit=200")
show("bybit", [float(x["fundingRate"]) for x in (d.get("result") or {}).get("list") or []])
d = get(f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={B}USDT&startTime={int(t0*1000)}&endTime={int(t1*1000)}&limit=1000")
show("binance", [float(x["fundingRate"]) for x in d] if isinstance(d, list) else [])
d = get(f"https://api.gateio.ws/api/v4/futures/usdt/funding_rate?contract={B}_USDT&from={int(t0)}&to={int(t1)}&limit=1000")
show("gate", [float(x["r"]) for x in d] if isinstance(d, list) else [])
