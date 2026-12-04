"""Read-only: what would the carry book's two legs really fill at? Walks Bybit order books for each coin.
usage: python depth.py MMT MEME HNT STABLE MOVE  [--sizes 2000,5000,10000,20000]"""
import json, sys, urllib.request
def get(path):
    with urllib.request.urlopen("https://api.bybit.com" + path, timeout=10) as r: return json.load(r)["result"]
def book(cat, sym):
    r = get(f"/v5/market/orderbook?category={cat}&symbol={sym}&limit={200 if cat=='spot' else 500}")
    return [(float(p), float(q)) for p, q in r["a"]], [(float(p), float(q)) for p, q in r["b"]]
def vwap(levels, usd):
    got = cost = 0.0
    for p, q in levels:
        take = min(q, (usd - cost) / p)
        got += take; cost += take * p
        if cost >= usd - 1e-9: return cost / got, True
    return (cost / got if got else None), False
args = [a for a in sys.argv[1:] if not a.startswith("--")]
sizes = [2000, 5000, 10000, 20000]
if "--sizes" in sys.argv: sizes = [float(x) for x in sys.argv[sys.argv.index("--sizes") + 1].split(",")]
args = [a for a in args if "," not in a]
for base in args:
    s = base.upper() + "USDT"
    try: pa, pb = book("linear", s); sa, sb = book("spot", s)
    except Exception as e: print(base, "error", e); continue
    pm, sm = (pa[0][0] + pb[0][0]) / 2, (sa[0][0] + sb[0][0]) / 2
    dp = lambda lv, n: sum(p * q for p, q in lv[:n])
    print(f"\n{s}: perp {pb[0][0]:.6g}/{pa[0][0]:.6g} spot {sb[0][0]:.6g}/{sa[0][0]:.6g}  basis(mid) {(pm/sm-1)*100:+.2f}%  "
          f"touch spreads perp {(pa[0][0]/pb[0][0]-1)*1e4:.0f} bp spot {(sa[0][0]/sb[0][0]-1)*1e4:.0f} bp")
    print(f"  depth within 1% of mid: perp ask ${sum(p*q for p,q in pa if p<=pm*1.01):,.0f} bid ${sum(p*q for p,q in pb if p>=pm*0.99):,.0f}  "
          f"spot ask ${sum(p*q for p,q in sa if p<=sm*1.01):,.0f} bid ${sum(p*q for p,q in sb if p>=sm*0.99):,.0f}")
    for usd in sizes:
        o1, f1 = vwap(pa, usd); o2, f2 = vwap(sb, usd); c1, f3 = vwap(pb, usd); c2, f4 = vwap(sa, usd)
        if None in (o1, o2, c1, c2): print(f"  ${usd:>7,.0f}: book empty"); continue
        slip = lambda v, t: abs(v / t - 1) * 1e4
        op = slip(o1, pa[0][0]) + slip(o2, sb[0][0]); cl = slip(c1, pb[0][0]) + slip(c2, sa[0][0])
        flag = "" if all((f1, f2, f3, f4)) else "  (book too thin: walked all levels returned)"
        print(f"  ${usd:>7,.0f}: beyond-touch slippage open {op:5.0f} bp ({op*usd/1e4:,.0f} $), close {cl:5.0f} bp "
              f"({cl*usd/1e4:,.0f} $), round trip {(op+cl)/100:.2f}% of size{flag}")
