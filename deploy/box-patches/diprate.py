"""diprate.py (12-04): dip fires per hour from dip-fires.jsonl, to tell a quiet market from a broken runner.
Slot -> UTC uses the current slot from the public Solana RPC (no key) at ~0.4 s/slot (approximate, +-10%).
Fires with act10 are from the patched trigger (after the restart). Usage: python diprate.py [path]"""
import collections, json, sys, time, urllib.request
path = sys.argv[1] if len(sys.argv) > 1 else "/root/ls/prev2/dip-fires.jsonl"
fires = []
for line in open(path):
    try:
        r = json.loads(line)
    except ValueError:
        continue
    if r.get("kind") == "dip":
        fires.append(r)
now = time.time()
try:
    req = urllib.request.Request("https://api.mainnet-beta.solana.com", data=json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "getSlot"}).encode(), headers={"Content-Type": "application/json"})
    cur = json.load(urllib.request.urlopen(req, timeout=10))["result"]
except Exception as e:
    cur = max((f["slot"] for f in fires), default=0)
    print("getSlot failed (%r): hours are relative to the last fire" % (e,))
by = collections.defaultdict(lambda: [0, 0])
for f in fires:
    t = now - (cur - f["slot"]) * 0.4
    k = time.strftime("%m-%d %H:00", time.gmtime(t))
    by[k][0] += 1
    by[k][1] += "act10" in f
print("fires %d (patched %d)  current slot %d" % (len(fires), sum(v[1] for v in by.values()), cur))
print("hour (UTC, approx)  fires  patched")
for k in sorted(by):
    print("%-18s %6d %8d" % (k, by[k][0], by[k][1]))
