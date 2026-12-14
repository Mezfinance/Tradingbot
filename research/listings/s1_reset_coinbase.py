"""12-14: reset a finished s1_rebuild.sh run so the Coinbase listing days and hours are rebuilt with the fixed
cex_catalog_b.py / cex_hours.py (the 4-year run booked every Coinbase listing at 00:00 the day before the real launch).
Run from the run folder (the one holding cex/ and done.*): backs up cex/catalog_b.json, cex/hours_ckpt.json and
cex/events.json as *.bak1214, drops the Coinbase rows from catalog_b and hours_ckpt, removes done.3 .. done.13.
Everything else (Upbit/other catalogues, price paths of unchanged events) is kept and reused.
Then rerun s1_rebuild.sh with the same S1_SINCE."""
import json, os, shutil
for f in ("cex/catalog_b.json", "cex/hours_ckpt.json", "cex/events.json"):
    if os.path.exists(f) and not os.path.exists(f + ".bak1214"): shutil.copy(f, f + ".bak1214")
cb = json.load(open("cex/catalog_b.json")); n0 = len(cb)
cb = {k: v for k, v in cb.items() if not k.startswith("coinbase:")}
json.dump(cb, open("cex/catalog_b.json.tmp", "w")); os.replace("cex/catalog_b.json.tmp", "cex/catalog_b.json")
ck = json.load(open("cex/hours_ckpt.json")) if os.path.exists("cex/hours_ckpt.json") else {}; c0 = len(ck)
ck = {k: v for k, v in ck.items() if ":coinbase:" not in k}
json.dump(ck, open("cex/hours_ckpt.json.tmp", "w")); os.replace("cex/hours_ckpt.json.tmp", "cex/hours_ckpt.json")
gone = [s for s in range(3, 14) if os.path.exists(f"done.{s}")]
for s in gone: os.remove(f"done.{s}")
print(f"catalog_b {n0} -> {len(cb)}, hours_ckpt {c0} -> {len(ck)}, removed done.{gone[0] if gone else '-'}..{gone[-1] if gone else '-'}; backups *.bak1214; now rerun s1_rebuild.sh")
