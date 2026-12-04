#!/bin/sh
# longwatch_patch.sh (12-04, "10x" thread): keep watching each pool past the first 240 s. Needs dip_patch.sh applied
# first (clock_patch.sh optional). Idempotent, anchored, backs up, byte-compiles, restores on a compile error.
#   run_localshred.py: --dip-ttl S (watch a pool this long, default 240 = old behaviour), --dip-idle S (drop a pool
#                      after S with no vault push, 0 = off), --dip-max-live N (cap watched pools, 0 = no cap),
#                      --dip-trade-age S (only fires with pool age <= S go to the executor, default 240, so real
#                      trades are unchanged; older fires are logged with trade_ok false = measure only).
#   Every dip fire is stamped with age_s = seconds since the pool was first watched.
# Usage: sh longwatch_patch.sh /root/ls/prev2/run_localshred.py   (dip_feed.py beside it must be the 12-04 copy)
set -e
RUNNER="${1:-/root/ls/prev2/run_localshred.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$RUNNER" <<'PYEOF'
import py_compile, shutil, sys, time

path = sys.argv[1]
marker = "--dip-trade-age"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker))
    sys.exit(0)
if "--dip-size" not in src:
    sys.exit("%s: dip_patch.sh is not applied, nothing written" % path)
edits = [
    ("    ap.add_argument(\"--dip-out\", default=\"dip-fires.jsonl\", help=\"dip fires + their mid-to-mid results\")\n",
     "    ap.add_argument(\"--dip-out\", default=\"dip-fires.jsonl\", help=\"dip fires + their mid-to-mid results\")\n"
     "    ap.add_argument(\"--dip-ttl\", type=float, default=240.0, help=\"seconds to watch each pool (240 = first 4 min only)\")\n"
     "    ap.add_argument(\"--dip-idle\", type=float, default=0.0, help=\"drop a pool after this many seconds with no vault push (0 = off)\")\n"
     "    ap.add_argument(\"--dip-max-live\", type=int, default=0, help=\"max pools watched at once (0 = no cap)\")\n"
     "    ap.add_argument(\"--dip-trade-age\", type=float, default=240.0, help=\"only fires on pools watched <= this many seconds are traded; older = measure only\")\n"),
    ("            _dwrite(dict(f, kind=\"dip\"))\n",
     "            _age = dipfeed.age_s(f[\"pool\"]) if dipfeed is not None else None\n"
     "            f = dict(f, age_s=_age, trade_ok=(_age is None or _age <= args.dip_trade_age))\n"
     "            _dwrite(dict(f, kind=\"dip\"))\n"
     "            if not f[\"trade_ok\"]:\n"
     "                print(\"[dip] %s age %.0fs > %.0fs: measure only\" % (f[\"pool\"][:8], _age, args.dip_trade_age), flush=True)\n"),
    ("            if executor is not None:\n                try:\n                    executor.trade(",
     "            if executor is not None and f[\"trade_ok\"]:\n                try:\n                    executor.trade("),
    ("                              log=lambda s: print(s, flush=True))\n        _dth.Thread(target=dipfeed.run, daemon=True).start()\n",
     "                              log=lambda s: print(s, flush=True), ttl_s=args.dip_ttl, idle_s=args.dip_idle,\n"
     "                              max_live=args.dip_max_live)\n"
     "        _dth.Thread(target=dipfeed.run, daemon=True).start()\n"
     "        print(\"[dip] watch: ttl %.0fs idle %.0fs max_live %d, trade only age <= %.0fs\" % (\n"
     "            args.dip_ttl, args.dip_idle, args.dip_max_live, args.dip_trade_age), flush=True)\n"),
]
out = src
for old, new in edits:
    n = out.count(old)
    if n != 1:
        sys.exit("%s: anchor found %d times, nothing written:\n%s" % (path, n, old[:120]))
    out = out.replace(old, new)
bak = "%s.bak-longwatch-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except py_compile.PyCompileError as e:
    shutil.copy2(bak, path)
    sys.exit("%s: compile failed, restored from %s: %s" % (path, bak, e))
print("%s: patched (backup %s)" % (path, bak))
PYEOF
