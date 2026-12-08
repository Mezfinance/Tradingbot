"""Which coins make the big book-confirmed spot gaps, and can they be done? (12-08)
python coins.py LOG.jsonl.gz [--min 0.03] [--top 40]
Reads the depth reads ('d') and transfer-status snapshots ('w') only. Per coin: reads, venue pairs, book gap,
depth $ that still nets > 0, and transfer status at the read: withdraw at the buy venue, deposit at the sell venue,
and whether the two venues list the same contract. Status is public only for gate/kucoin/bitget/htx/bithumb/coinbase."""
import argparse
from collections import defaultdict, Counter
import report as RP


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("logs", nargs="+")
    ap.add_argument("--min", type=float, default=0.03)
    ap.add_argument("--top", type=int, default=40)
    a = ap.parse_args()
    R = RP.load(a.logs)
    ws = R.get("w", [])
    rs = R.get("r", [])
    days = max((rs[-1]["t"] - rs[0]["t"]) / 86400, 1e-9) if rs else 1
    by = defaultdict(list)
    for d in R.get("d", []):
        if RP.kind(d["A"]) == "spot" and d["gross"] >= a.min:
            by[d["b"]].append(d)
    cls_n, cls_c = Counter(), defaultdict(set)
    rows = []
    for b, ds in by.items():
        pairs = Counter(f"{RP.venue(d['A'])}>{RP.venue(d['B'])}" for d in ds)
        st = Counter()
        for d in ds:
            w = RP.nearest(ws, d["t"])
            ww = w["w"] if w else {}
            wa = (ww.get(RP.venue(d["A"])) or {}).get(b)
            wb = (ww.get(RP.venue(d["B"])) or {}).get(b)
            cm = RP.contract_mismatch(ww, b, d["A"], d["B"])
            if cm:
                k = "different contract"
            elif (wa is not None and not wa[1]) or (wb is not None and not wb[0]):
                k = "transfer closed"
            elif wa is not None and wb is not None:
                k = "both open" + (" (same contract)" if cm is False else " (contract unchecked)")
            else:
                k = "status unknown"
            st[k] += 1; cls_n[k] += 1; cls_c[k].add(b)
        rows.append((len(ds), b, pairs, RP.med([d["gross"] for d in ds]), RP.med([d.get("usd") or 0 for d in ds]),
                     RP.med([d.get("pnl") or 0 for d in ds]), st))
    n = sum(cls_n.values())
    print(f"=== SPOT GAPS >= {a.min:.1%} ON THE BOOK: {n} depth reads, {len(by)} coins, {days * 24:.1f} h")
    for k, v in cls_n.most_common():
        print(f"   {k:32s} reads {v:6d} ({v / max(n, 1):.0%})  coins {len(cls_c[k])}")
    print(f"\n   top {a.top} coins by reads (gap = book gap; depth = $ until the margin hits 0; pnl = book P&L at that size)")
    for cnt, b, pairs, g, usd, pnl, st in sorted(rows, key=lambda r: -r[0])[: a.top]:
        print(f"   {b:10s} reads {cnt:5d} gap {RP.pct(g)} depth ${usd:9,.0f} pnl ${pnl:7,.0f}  "
              f"{' '.join(f'{p}:{c}' for p, c in pairs.most_common(4))}  | {', '.join(f'{k} {c}' for k, c in st.most_common())}")


if __name__ == "__main__":
    main()
