"""Which venues could have taken each paper short-book trade (run on the shortbook-paper machine).
Bybit / Gate / Binance come from the perp quotes the book stored at entry; MEXC from its public contract list
(createTime <= entry). Also checks 'no perp' skips for MEXC. Read only."""
import json, sqlite3, urllib.request
db = sqlite3.connect("file:/data/shortbook.db?mode=ro", uri=True); db.row_factory = sqlite3.Row
try:
    mx = {x["symbol"][:-5]: x["createTime"] / 1000 for x in
          json.load(urllib.request.urlopen("https://contract.mexc.com/api/v1/contract/detail", timeout=20))["data"] if x["symbol"].endswith("_USDT")}
except Exception as e:
    mx = {}; print("mexc list failed:", e)
rows = db.execute("SELECT p.*, l.data AS ld FROM positions p JOIN listings l ON l.id = p.listing_id ORDER BY entry_ts").fetchall()
print(f"{'base':10} {'group':11} {'venue':8} {'pnl%':>7}  bybit gate mexc")
cov = {k: [] for k in ("all", "bybit", "gate", "bybit+gate", "bybit+gate+mexc")}
for r in rows:
    perps = set((json.loads(r["ld"] or "{}").get("perps") or {}).keys())
    m = r["base"] in mx and mx[r["base"]] <= r["entry_ts"]
    pnl = r["pnl_usd"] if r["pnl_usd"] is not None else None
    pct = (pnl / r["size_usd"] * 100) if pnl is not None else None
    by, ga = "bybit" in perps, "gate" in perps
    print(f"{r['base']:10} {r['group_name']:11} {r['venue']:8} {('%+.1f' % pct) if pct is not None else 'open':>7}  "
          f"{'Y' if by else '-':5} {'Y' if ga else '-':4} {'Y' if m else '-'}")
    for k, ok in (("all", True), ("bybit", by), ("gate", ga), ("bybit+gate", by or ga), ("bybit+gate+mexc", by or ga or m)):
        if ok: cov[k].append(pct)
print()
for k, v in cov.items():
    c = [x for x in v if x is not None]
    print(f"{k:16} trades {len(v):3}  closed {len(c):3}  mean closed {sum(c)/len(c) if c else 0:+.1f}%")
sk = db.execute("SELECT base, venue, kind FROM listings WHERE reason LIKE 'no perp%'").fetchall()
print(f"\n'no perp' skips: {len(sk)}; on MEXC now: {[s['base'] for s in sk if s['base'] in mx]}")
