"""How much of a token can be borrowed for a spot short right now. Read only (GETs, no orders). Run on
shortbook-paper: python borrow_amount.py HAEDAL. Uses the live keys from env through shortbook.live's signers;
private reads need the key to have spot/margin read permission, else the error is printed."""
import json, sys, urllib.request
from shortbook.live import venues_from_env

B = (sys.argv[1] if len(sys.argv) > 1 else "HAEDAL").upper()
def pub(url):
    try:
        return json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "sb"}), timeout=20))
    except Exception as e:
        return {"_error": str(e)[:200]}
def show(label, f):
    try:
        print(f"{label}: {json.dumps(f(), default=str)[:600]}")
    except Exception as e:
        print(f"{label}: failed: {str(e)[:250]}")

v = venues_from_env()
print(f"== Bybit {B}")
d = pub(f"https://api.bybit.com/v5/spot-margin-trade/data?coin={B}")
for lvl in (d.get("result") or {}).get("vipCoinList") or []:
    for c in lvl.get("list") or []:
        if c.get("currency") == B:
            print(f"public, VIP '{lvl.get('vipLevel')}': borrowable {c.get('borrowable')}, max borrow per account "
                  f"{c.get('maxBorrowingAmount')}, hourly rate {c.get('hourlyBorrowRate')}")
by = v.get("bybit")
if by:
    show("our account: collateral-info (availableToBorrow = what the platform can lend us now)",
         lambda: [{k: x.get(k) for k in ("currency", "borrowable", "availableToBorrow", "maxBorrowingAmount",
                                          "freeBorrowingAmount", "hourlyBorrowRate", "borrowAmount")}
                  for x in by._req("GET", "/v5/account/collateral-info", {"currency": B}).get("list") or []])
    show("our account: max-borrowable (limited by our collateral)",
         lambda: by._req("GET", "/v5/spot-margin-trade/max-borrowable", {"currency": B}))
else:
    print("no Bybit key in env")

print(f"\n== Gate {B}")
print("public margin pair:", json.dumps(pub(f"https://api.gateio.ws/api/v4/margin/uni/currency_pairs/{B}_USDT"))[:300])
ga = v.get("gate")
if ga:
    show("our account: max borrowable on the HAEDAL_USDT isolated pair",
         lambda: ga._req("GET", "/margin/uni/borrowable", {"currency": B, "currency_pair": f"{B}_USDT"}))
    show("our account: unified-account max borrowable",
         lambda: ga._req("GET", "/unified/borrowable", {"currency": B}))
else:
    print("no Gate key in env")
