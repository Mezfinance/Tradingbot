"""Read-only (12-16, Jerome: send->land drifted to ~2 slots while shred lag is ~0.4): where does the extra slot go?
Per run from nojito-trades.jsonl: land-slot mix (buy_slot - send_slot), react (send_slot - sig_slot), retried buys (attempt > 0),
position of our buy in its block, by UTC hour. Then for the last --n landed trades of the newest run, on-chain:
SKIPPED slots between send and land (getBlocks: a skipped leader slot counts in land_slots but costs nothing real), the
leader of each slot in send..land (getSlotLeaders) and which leaders the slow landings sat behind. Then the priority fee we pay
(PRIORITY_MICRO / CU_LIMIT in the runner's env) vs recent pumpswap priority fees (getRecentPrioritizationFees), and
[nojito] staked/swqos send errors per runner log. Sends nothing.
Usage: cd /root/ls && set -a && . ~/.shredenv && set +a && ~/sv/bin/python -u prev2/landcheck.py [--n 40]"""
import collections as C, glob, json, os, sys, time, urllib.request

D = "/root/ls/prev2"
N = int(sys.argv[sys.argv.index("--n") + 1]) if "--n" in sys.argv else 40
RPC = os.environ.get("RPC") or os.environ.get("SOLANA_RPC") or ""
PUMPSWAP = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"


def rpc(method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for i in range(3):
        try:
            r = json.load(urllib.request.urlopen(urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json"}), timeout=15))
            if "error" in r:
                print("  rpc %s error: %s" % (method, str(r["error"])[:150]))
                return None
            return r.get("result")
        except Exception as e:
            if i == 2:
                print("  rpc %s failed: %r" % (method, e))
            time.sleep(1)
    return None


def cnt(xs):
    c = C.Counter(xs)
    return " ".join("%s:%d" % (k, c[k]) for k in sorted(c, key=lambda v: (v is None, v)))


rows = []
for l in open(os.path.join(D, "nojito-trades.jsonl")):
    try:
        rows.append(json.loads(l))
    except Exception:
        pass
runs = []
for r in rows:
    if r.get("n_trades") == 1 or not runs:
        runs.append([])
    runs[-1].append(r)

print("== 1. per run (land = buy_slot - send_slot; react = send_slot - sig_slot; retried = buy attempt > 0; pos = our tx index / block txs)")
for s in runs:
    L = [r for r in s if r.get("landed")]
    if not L:
        continue
    lnd = [r.get("land_slots") for r in L]
    rea = [(r["send_slot"] - r["sig_slot"]) if r.get("send_slot") and r.get("sig_slot") else None for r in L]
    pos = []
    for r in L:
        try:
            a, b = str(r.get("buy_pos")).split("/")
            pos.append(int(a) / max(1, int(b)))
        except Exception:
            pass
    good = [x for x in lnd if x is not None]
    print("%s  n %3d  land mean %.2f [%s]  react [%s]  retried %d  land of retried [%s]  pos med %s" % (
        time.strftime("%m-%d %H:%M", time.gmtime(s[0].get("ts", 0))), len(L), sum(good) / max(1, len(good)), cnt(lnd), cnt(rea),
        sum(1 for r in L if (r.get("attempt") or 0) > 0), cnt([r.get("land_slots") for r in L if (r.get("attempt") or 0) > 0]),
        ("%.2f" % sorted(pos)[len(pos) // 2]) if pos else "-"))

print("\n== 2. land by UTC hour, all runs (hour: n, mean land)")
H = C.defaultdict(list)
for r in rows:
    if r.get("landed") and r.get("land_slots") is not None and r.get("ts"):
        H[time.gmtime(r["ts"]).tm_hour].append(r["land_slots"])
print("  " + "  ".join("%02d: %d %.2f" % (h, len(v), sum(v) / len(v)) for h, v in sorted(H.items())))

last = [r for r in runs[-1] if r.get("landed") and r.get("send_slot") and r.get("buy_slot")][-N:]
print("\n== 3. last %d landed trades of the newest run, on-chain (skipped = slots in send..land with no block)" % len(last))
if not RPC:
    print("  RPC not set: run with ~/.shredenv loaded")
else:
    lo = min(r["send_slot"] for r in last)
    hi = max(r["buy_slot"] for r in last)
    leaders = {}
    for st in range(lo, hi + 1, 4000):
        res = rpc("getSlotLeaders", [st, min(4000, hi + 1 - st)])
        for i, v in enumerate(res or []):
            leaders[st + i] = v
    real, slow_ldr, all_ldr, skipped_tot = [], C.Counter(), C.Counter(), 0
    for r in last:
        a, b = r["send_slot"], r["buy_slot"]
        blocks = rpc("getBlocks", [a, b]) or []
        sk = (b - a + 1) - len(blocks)
        skipped_tot += sk
        real.append((b - a) - sk)
        ld = leaders.get(a + 1, "?")
        all_ldr[ld[:8]] += 1
        if b - a >= 2:
            slow_ldr[ld[:8]] += 1
        print("  #%-4s %s send %d land %d (+%d)  skipped %d  real +%d  attempt %s  leaders %s" % (
            r.get("n_trades"), r.get("pool", "")[:8], a, b, b - a, sk, (b - a) - sk, r.get("attempt"),
            " ".join(leaders.get(x, "?")[:6] for x in range(a, b + 1))))
    if last:
        print("  land as logged [%s]  land minus skipped slots [%s]  skipped slots total %d" % (
            cnt([r["buy_slot"] - r["send_slot"] for r in last]), cnt(real), skipped_tot))
        print("  leader of send+1 on slow (+2 or more) landings: %s" % dict(slow_ldr.most_common(8)))
        print("  leader of send+1 on all landings:              %s" % dict(all_ldr.most_common(8)))

print("\n== 4. priority fee: ours vs recent pumpswap fees (micro-lamports per CU)")
ours = {}
try:
    import subprocess
    pid = subprocess.run(["pgrep", "-f", "[r]un_localshred.py"], capture_output=True, text=True).stdout.split()
    if pid:
        for kv in open("/proc/%s/environ" % pid[0], "rb").read().split(b"\0"):
            k, _, v = kv.decode(errors="replace").partition("=")
            if k in ("PRIORITY_MICRO", "CU_LIMIT", "BUY_RETRIES", "BUY_RETRY_S"):
                ours[k] = v
except Exception as e:
    print("  env read failed: %r" % (e,))
print("  runner env: %s (unset = probe.py default)" % (ours or "runner not running / none set"))
try:
    import re
    src = open("/root/ls/probe.py").read()
    print("  probe.py fee lines: " + " | ".join(sorted({l.strip()[:110] for l in src.splitlines()
          if re.search(r"self\.cu\s*=|PRIORITY|CU_LIMIT|cu_limit", l) and "#" not in l.strip()[:1]})[:6]))
except Exception as e:
    print("  probe.py read failed: %r" % (e,))
fees = rpc("getRecentPrioritizationFees", [[PUMPSWAP]]) if RPC else None
est = rpc("getPriorityFeeEstimate", [{"accountKeys": [PUMPSWAP], "options": {"includeAllPriorityFeeLevels": True}}]) if RPC else None
if est:
    print("  Helius estimate (pumpswap): %s" % {k: int(v) for k, v in (est.get("priorityFeeLevels") or {}).items()})
if fees:
    v = sorted(f.get("prioritizationFee", 0) for f in fees)
    q = lambda p: v[min(len(v) - 1, int(p * len(v)))]
    print("  pumpswap last %d slots: p50 %d  p75 %d  p90 %d  p95 %d  max %d" % (len(v), q(.5), q(.75), q(.9), q(.95), v[-1]))

print("\n== 5. send errors per runner log ([nojito] ... error / send failed)")
for f in sorted(glob.glob(os.path.join(D, "dip-measure*.log")), key=os.path.getmtime)[-6:]:
    e = C.Counter()
    try:
        for line in open(f, errors="replace"):
            if line.startswith("[nojito]") and ("error" in line or "send failed" in line):
                e[("swqos" if " swqos " in line else "staked") + (" fail" if "send failed" in line else " err")] += 1
    except Exception:
        continue
    print("  %-45s %s" % (os.path.basename(f), dict(e) or "none"))
