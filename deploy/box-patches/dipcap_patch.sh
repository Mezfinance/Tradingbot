#!/bin/sh
# dipcap_patch.sh (12-05): cap the dip buy at DIP_MAX_SOL so a 0.5%-of-pool buy in a big pool can't ask for more
# SOL than the wallet holds (keep a fee/rent reserve below the balance). Needs dip_patch.sh on probe.py first.
# Unset or 0 = no cap (old behaviour). Idempotent, anchored, backs up, byte-compiles, restores on a compile error.
# Usage: sh dipcap_patch.sh /root/ls/probe.py
set -e
PROBE="${1:-/root/ls/probe.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$PROBE" <<'PYEOF'
import py_compile, shutil, sys, time

path = sys.argv[1]
marker = "DIP_MAX_SOL"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker))
    sys.exit(0)
old = "            lam = int(_spf * _sol_res)\n"
new = (old +
       "            _dmx = float(os.environ.get(\"DIP_MAX_SOL\", \"0\") or 0)   # dipcap: never ask for more than this\n"
       "            if _dmx > 0 and lam > _dmx * 1e9:\n"
       "                print(\"[probe] dip size %.4f SOL capped at DIP_MAX_SOL %.4f\" % (lam / 1e9, _dmx), flush=True)\n"
       "                lam = int(_dmx * 1e9)\n")
n = src.count(old)
if n != 1:
    sys.exit("%s: anchor found %d times (is dip_patch.sh applied?), nothing written" % (path, n))
bak = "%s.bak-dipcap-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(src.replace(old, new))
try:
    py_compile.compile(path, doraise=True)
except py_compile.PyCompileError as e:
    shutil.copy2(bak, path)
    sys.exit("%s: compile failed, restored from %s: %s" % (path, bak, e))
print("%s: patched (backup %s)" % (path, bak))
PYEOF
