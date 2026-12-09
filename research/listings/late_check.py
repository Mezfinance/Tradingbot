"""Why did the short book see a listing late? Read only; run on shortbook-paper: python late_check.py CLEAR [upbit]
Prints the listing row, the book's uptime around it (hourly equity rows, loop errors, restarts), and the venue's
real first trading minute (walks Upbit 1-minute candles back to the start, since the book reads only the last 200)."""
import json, sqlite3, sys, time, urllib.request
B, V = sys.argv[1].upper(), (sys.argv[2] if len(sys.argv) > 2 else "upbit")
day = lambda t: time.strftime("%m-%d %H:%M:%S", time.gmtime(t)) if t else "-"
def get(u):
    return json.load(urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "sb"}), timeout=20))
db = sqlite3.connect("file:/data/shortbook.db?mode=ro", uri=True); db.row_factory = sqlite3.Row
r = db.execute("SELECT * FROM listings WHERE base=? AND venue=?", (B, V)).fetchone()
if not r: sys.exit("no listing row")
print(f"listing {V} {r['symbol']}: seen {day(r['seen_ts'])}  first trade (book) {day(r['trade_ts'])}  {r['status']}: {r['reason']}")
m = db.execute("SELECT first_seen FROM markets WHERE venue=? AND base=?", (V, B)).fetchone()
print("markets.first_seen:", day(m["first_seen"]) if m else "-")
t0 = (r["trade_ts"] or r["seen_ts"]) - 6 * 3600
eq = [x["ts"] for x in db.execute("SELECT ts FROM equity WHERE ts BETWEEN ? AND ? ORDER BY ts", (t0, r["seen_ts"] + 3 * 3600))]
gaps = [(a, b) for a, b in zip(eq, eq[1:]) if b - a > 2 * 3600]
print(f"hourly equity rows {day(t0)} .. seen+3h: {len(eq)}; gaps over 2 h: " + (", ".join(f"{day(a)} -> {day(b)}" for a, b in gaps) or "none"))
for e in db.execute("SELECT ts, kind, data FROM events WHERE ts BETWEEN ? AND ? AND kind NOT IN ('skip','short_open','short_close') ORDER BY ts", (t0, r["seen_ts"] + 600)):
    print("  event", day(e["ts"]), e["kind"], e["data"][:160])
if V == "upbit":
    to, first = None, None
    for _ in range(40):
        u = f"https://api.upbit.com/v1/candles/minutes/1?market={r['symbol']}&count=200" + (f"&to={to}" if to else "")
        d = get(u)
        if not d: break
        first = d[-1]["candle_date_time_utc"]; to = first + "Z"
        if len(d) < 200: break
        time.sleep(0.15)
    print("Upbit real first 1-min candle (UTC):", first)
    d = get(f"https://api.upbit.com/v1/candles/minutes/1?market={r['symbol']}&count=200")
    print(f"last 200 candles span {d[-1]['candle_date_time_utc']} .. {d[0]['candle_date_time_utc']}")
    print("other Upbit markets for", B, [x["market"] for x in get("https://api.upbit.com/v1/market/all") if x["market"].endswith("-" + B)])
