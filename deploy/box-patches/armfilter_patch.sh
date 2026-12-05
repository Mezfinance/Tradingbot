#!/bin/sh
# armfilter_patch.sh (12-05, Jerome "let's do it"): trade filter for the armed dip book. Needs dip_patch.sh +
# longwatch_patch.sh applied first. Idempotent, anchored, backs up, byte-compiles, restores on a compile error.
#   run_localshred.py: --dip-trade-act10 N  (only fires with >= N active slots in the 10 before N go to the executor;
#                                            default 0 = off)
#                      --dip-trade-hi X     (only fires whose move at the fire is < X down are traded, e.g. 0.30 while
#                                            the measure band stays 20-50%; default 0 = same as --dip-hi)
#   Combined with --dip-trade-age (default 240 s). Every fire is still logged; trade_ok says whether it was traded
#   and skip_why says which filter blocked it.
# Usage: sh armfilter_patch.sh /root/ls/prev2/run_localshred.py
set -e
RUNNER="${1:-/root/ls/prev2/run_localshred.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$RUNNER" <<'PYEOF'
import py_compile, shutil, sys, time

path = sys.argv[1]
marker = "--dip-trade-act10"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker))
    sys.exit(0)
if "--dip-trade-age" not in src:
    sys.exit("%s: longwatch_patch.sh is not applied, nothing written" % path)
edits = [
    ("    ap.add_argument(\"--dip-trade-age\", type=float, default=240.0, help=\"only fires on pools watched <= this many seconds are traded; older = measure only\")\n",
     "    ap.add_argument(\"--dip-trade-age\", type=float, default=240.0, help=\"only fires on pools watched <= this many seconds are traded; older = measure only\")\n"
     "    ap.add_argument(\"--dip-trade-act10\", type=int, default=0, help=\"only fires with >= this many active slots in the 10 before N are traded (0 = off)\")\n"
     "    ap.add_argument(\"--dip-trade-hi\", type=float, default=0.0, help=\"only fires < this far down at the fire are traded (0 = --dip-hi)\")\n"),
    ("            f = dict(f, age_s=_age, trade_ok=(_age is None or _age <= args.dip_trade_age))\n",
     "            _why = []\n"
     "            if _age is not None and _age > args.dip_trade_age:\n"
     "                _why.append(\"age\")\n"
     "            if args.dip_trade_act10 > 0 and (f.get(\"act10\") or 0) < args.dip_trade_act10:\n"
     "                _why.append(\"act10\")\n"
     "            if args.dip_trade_hi > 0 and -f[\"move_fire\"] >= args.dip_trade_hi:\n"
     "                _why.append(\"band\")\n"
     "            f = dict(f, age_s=_age, trade_ok=not _why, skip_why=\",\".join(_why))\n"),
    ("            if not f[\"trade_ok\"]:\n"
     "                print(\"[dip] %s age %.0fs > %.0fs: measure only\" % (f[\"pool\"][:8], _age, args.dip_trade_age), flush=True)\n",
     "            if not f[\"trade_ok\"]:\n"
     "                print(\"[dip] %s not traded (%s): age %s act10 %s move %+.1f%%\" % (f[\"pool\"][:8], f[\"skip_why\"],\n"
     "                      \"-\" if _age is None else \"%.0fs\" % _age, f.get(\"act10\"), 100 * f[\"move_fire\"]), flush=True)\n"),
    ("        print(\"[dip] watch: ttl %.0fs idle %.0fs max_live %d, trade only age <= %.0fs\" % (\n"
     "            args.dip_ttl, args.dip_idle, args.dip_max_live, args.dip_trade_age), flush=True)\n",
     "        print(\"[dip] watch: ttl %.0fs idle %.0fs max_live %d, trade only age <= %.0fs\" % (\n"
     "            args.dip_ttl, args.dip_idle, args.dip_max_live, args.dip_trade_age), flush=True)\n"
     "        print(\"[dip] trade filter: act10 >= %d, move < %.0f%% down, age <= %.0fs\" % (\n"
     "            args.dip_trade_act10, 100 * (args.dip_trade_hi or args.dip_hi), args.dip_trade_age), flush=True)\n"),
]
out = src
for old, new in edits:
    n = out.count(old)
    if n != 1:
        sys.exit("%s: anchor found %d times, nothing written:\n%s" % (path, n, old[:120]))
    out = out.replace(old, new)
bak = "%s.bak-armfilter-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except py_compile.PyCompileError as e:
    shutil.copy2(bak, path)
    sys.exit("%s: compile failed, restored from %s: %s" % (path, bak, e))
print("%s: patched (backup %s)" % (path, bak))
PYEOF
