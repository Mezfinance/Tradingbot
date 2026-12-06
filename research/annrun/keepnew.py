"""Check / clean events.jsonl after two prices.py versions ran at once (12-06).
Rows from the fixed script (md5 ddbbcbf6) carry 'list_px' whenever a listing was found; the old script never wrote it.
  python keepnew.py [/tmp/ann/events.jsonl]           report only
  python keepnew.py [/tmp/ann/events.jsonl] --write   back up to .bak, keep fixed-script rows (dedupe by key, last wins),
                                                      drop old-shaped rows and no_listing_found/error rows (redone on --resume)
"""
import json, os, shutil, sys, collections
args = [a for a in sys.argv[1:] if a != "--write"]
path = args[0] if args else "/tmp/ann/events.jsonl"
rows = [json.loads(l) for l in open(path) if l.strip()]
def kind(r):
    if "list_px" in r:
        return "fixed"
    if "list_ts" in r:
        return "old"
    return "no_listing"   # no_listing_found / error: same shape in both versions
c = collections.Counter(kind(r) for r in rows)
keys = collections.Counter(r["key"] for r in rows)
print(f"rows {len(rows)}  fixed-script {c['fixed']}  old-script {c['old']}  no-listing/error {c['no_listing']}  "
      f"duplicate keys {sum(1 for k in keys.values() if k > 1)}")
if "--write" in sys.argv:
    keep = {}
    for r in rows:
        if kind(r) == "fixed":
            keep[r["key"]] = r
    shutil.copy(path, path + ".bak")
    tmp = path + ".tmp"
    with open(tmp, "w") as fo:
        for r in keep.values():
            fo.write(json.dumps(r) + "\n")
    os.replace(tmp, path)
    print(f"kept {len(keep)} rows, backup {path}.bak; now rerun prices.py with --resume")
