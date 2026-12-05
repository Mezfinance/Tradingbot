"""How much open interest the other perp venues add on top of Binance, per token, right now. Read only, public
endpoints; run on shortbook-paper (syd reaches every venue): python oi_spread.py [max_tokens]
Sample: tokens with a Bybit perp whose Bybit OI is $1M-$150M (the size range of Strategy 1's shorts). Prints, per
venue, the median and aggregate OI relative to Binance, and the multiplier the capacity curve needs:
 all venues / Binance, and venues Jerome can use (no Binance) / Binance. Also the paper book's own entries."""
import json, sqlite3, statistics as st, sys, urllib.request
from shortbook.http import Http
from shortbook.venues import BinancePerp, norm

N = int(sys.argv[1]) if len(sys.argv) > 1 else 80
def get(url, body=None):
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode() if body else None,
                                     headers={"User-Agent": "sb", "Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req, timeout=30))
    except Exception as e:
        print("  fail", url[:60], str(e)[:120]); return None
def f(x):
    try: return float(x)
    except (TypeError, ValueError): return 0.0

h = Http(min_interval_s=0.15)
oi = {}                       # venue -> {base: usd}
def put(v, base, usd):
    if usd and usd > 0:
        oi.setdefault(v, {}); oi[v][base] = oi[v].get(base, 0) + usd

bn = BinancePerp(h)
d = get("https://api.bybit.com/v5/market/tickers?category=linear") or {}
for x in (d.get("result") or {}).get("list") or []:
    s = x.get("symbol", "")
    if s.endswith("USDT"):
        put("bybit", norm(s[:-4])[0], f(x.get("openInterestValue")))
gc = {x["name"]: f(x.get("quanto_multiplier")) for x in (get("https://api.gateio.ws/api/v4/futures/usdt/contracts") or [])}
for x in get("https://api.gateio.ws/api/v4/futures/usdt/tickers") or []:
    n = x.get("contract", "")
    if n.endswith("_USDT"):
        put("gate", norm(n[:-5])[0], f(x.get("total_size")) * gc.get(n, 0) * f(x.get("last")))
for x in (get("https://www.okx.com/api/v5/public/open-interest?instType=SWAP") or {}).get("data") or []:
    i = x.get("instId", "")
    if i.endswith("-USDT-SWAP"):
        put("okx", norm(i[:-10])[0], f(x.get("oiUsd")))
for x in (get("https://api.bitget.com/api/v2/mix/market/tickers?productType=USDT-FUTURES") or {}).get("data") or []:
    s = x.get("symbol", "")
    if s.endswith("USDT"):
        put("bitget", norm(s[:-4])[0], f(x.get("holdingAmount")) * f(x.get("lastPr")))
mc = {x["symbol"]: f(x.get("contractSize")) for x in ((get("https://contract.mexc.com/api/v1/contract/detail") or {}).get("data") or [])}
for x in (get("https://contract.mexc.com/api/v1/contract/ticker") or {}).get("data") or []:
    s = x.get("symbol", "")
    if s.endswith("_USDT"):
        put("mexc", norm(s[:-5])[0], f(x.get("holdVol")) * mc.get(s, 0) * f(x.get("lastPrice")))
hl = get("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"})
if hl:
    for u, c in zip(hl[0]["universe"], hl[1]):
        put("hyperliquid", norm(u["name"])[0], f(c.get("openInterest")) * f(c.get("markPx")))
for v in oi:
    print(f"{v:12} perps with OI: {len(oi[v])}")

# Binance per symbol (one call each) for the sample
bcs = bn.contracts() or {}
sample = sorted((b for b, u in oi.get("bybit", {}).items() if 1e6 <= u <= 150e6 and b in bcs), key=lambda b: -oi["bybit"][b])[:N]
for b in sample:
    q = bn.quote(bcs[b])
    if q and q.oi_usd:
        put("binance", b, q.oi_usd)
sample = [b for b in sample if b in oi.get("binance", {})]
VEN = ["binance", "bybit", "okx", "bitget", "gate", "mexc", "hyperliquid"]
USE = ["bybit", "okx", "bitget", "gate", "mexc", "hyperliquid"]
if not sample:
    sys.exit("no sample: Bybit or Binance answered nothing (see the fail lines above)")
print(f"\nsample: {len(sample)} tokens on Binance and Bybit with Bybit OI $1M-$150M")
tot = {v: sum(oi.get(v, {}).get(b, 0) for b in sample) for v in VEN}
for v in VEN:
    r = [oi.get(v, {}).get(b, 0) / oi["binance"][b] for b in sample]
    print(f"{v:12} listed {sum(1 for x in r if x > 0):3}/{len(sample)}  aggregate x{tot[v]/tot['binance']:.2f} of Binance  "
          f"median x{st.median(r):.2f}")
allr = [sum(oi.get(v, {}).get(b, 0) for v in VEN) / oi["binance"][b] for b in sample]
user = [sum(oi.get(v, {}).get(b, 0) for v in USE) / oi["binance"][b] for b in sample]
bg = [sum(oi.get(v, {}).get(b, 0) for v in ("bybit", "gate")) / oi["binance"][b] for b in sample]
print(f"\nMULTIPLIER vs Binance-only OI: all venues x{sum(tot.values())/tot['binance']:.2f} aggregate (median x{st.median(allr):.2f}); "
      f"without Binance x{sum(tot[v] for v in USE)/tot['binance']:.2f} (median x{st.median(user):.2f}); "
      f"Bybit+Gate x{(tot['bybit']+tot['gate'])/tot['binance']:.2f} (median x{st.median(bg):.2f})")

db = sqlite3.connect("file:/data/shortbook.db?mode=ro", uri=True)
print("\npaper book entries (OI at entry, $M):")
for base, data in db.execute("SELECT l.base, l.data FROM positions p JOIN listings l ON l.id=p.listing_id ORDER BY p.id"):
    perps = json.loads(data or "{}").get("perps") or {}
    print(f"  {base:10} " + "  ".join(f"{v} {(x.get('oi_usd') or 0)/1e6:.1f}" for v, x in perps.items())
          + f"   | now: " + "  ".join(f"{v} {oi[v][base]/1e6:.1f}" for v in VEN if base in oi.get(v, {})))
