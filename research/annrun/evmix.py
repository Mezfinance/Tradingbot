"""Status mix of a partial or full prices.py run: python evmix.py [/tmp/ann/events.jsonl]"""
import json, sys, collections
rows = [json.loads(l) for l in open(sys.argv[1] if len(sys.argv) > 1 else "/tmp/ann/events.jsonl") if l.strip()]
c = collections.Counter((r["venue"], r["market"], r["status"].split(":")[0]) for r in rows)
print("rows", len(rows))
for k in sorted(c):
    print(f"  {k[0]:8} {k[1]:5} {k[2]:22} {c[k]}")
gaps = collections.defaultdict(list)
for r in rows:
    if r["status"] == "notice_after_listing":
        gaps[(r["venue"], r["market"])].append((r["ann_ts"] - r["list_ts"]) / 60)
print("notice_after_listing: minutes the market traded before the notice (p10 / median / p90)")
for k, g in sorted(gaps.items()):
    g.sort()
    print(f"  {k[0]:8} {k[1]:5} n={len(g):4}  {g[len(g)//10]:8.1f} {g[len(g)//2]:8.1f} {g[len(g)*9//10]:8.1f}")
nr = [r for r in rows if r["status"] == "no_ref"]
print("no_ref examples (sym, refs seen with ratio, dex rejected):")
for r in nr[:15]:
    seen = [(s.get("name"), None if s.get("ratio") is None else round(s["ratio"], 2)) for s in r.get("refs_seen") or []]
    dx = r.get("dex_rejected") or {}
    print(f"  {r['venue']}:{r['market']}:{r['sym']:10} refs {seen[:4]} dex {dx.get('name')} {None if dx.get('ratio') is None else round(dx['ratio'], 2)}")
