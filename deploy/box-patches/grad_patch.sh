#!/bin/sh
# grad_patch.sh (12-16): pump.fun graduation sniper, MEASURE mode, inside the prev2 runner (the proxy on 9898 serves
# ONE subscriber, so the sniper rides the dip runner's connection). Never trades.
# Idempotent, anchored, backs up, byte-compiles, restores on a compile error.
#   run_localshred.py: --grad 1 [--grad-out grad-events.jsonl]
# Needs grad_watch.py beside the runner, and $HELIUS_API_KEY (research key, ~/.shredenv) for the decode/seed check
# (getSignaturesForAddress + getTransaction of each new pool's first tx, 20 s after it).
# Usage: sh grad_patch.sh /root/ls/prev2/run_localshred.py
set -e
RUNNER="${1:-/root/ls/prev2/run_localshred.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$RUNNER" <<'PYEOF'
import os, py_compile, shutil, subprocess, sys, time

path = sys.argv[1]
marker = "--grad-out"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker))
    sys.exit(0)
here = os.path.dirname(os.path.abspath(path))
if not os.path.exists(os.path.join(here, "grad_watch.py")):
    sys.exit("grad_watch.py missing beside the runner: copy it first, nothing written")
env = dict(os.environ, PYTHONPATH=os.pathsep.join([here, os.path.dirname(here)] +
                                                   [p for p in [os.environ.get("PYTHONPATH")] if p]))
chk = subprocess.run([sys.executable, "-c",
                      "import localshred_consumer as lc, grad_watch as gw\n"
                      "assert hasattr(lc.Consumer, 'on_tx'), 'Consumer.on_tx missing'\n"
                      "print('imports ok', lc.__file__, gw.MIGRATE.hex(), gw.MIGRATE_V2.hex())"],
                     cwd=here, env=env, capture_output=True, text=True)
if chk.returncode != 0:
    sys.exit("box modules don't import cleanly, nothing written:\n" + chk.stderr[-800:])
print(chk.stdout.strip())
edits = [
    ("    args = ap.parse_args()\n",
     "    ap.add_argument(\"--grad\", type=int, default=0, help=\"1 = graduation sniper MEASURE watch (12-16), never trades\")\n"
     "    ap.add_argument(\"--grad-out\", default=\"grad-events.jsonl\", help=\"migration + verify records\")\n"
     "    args = ap.parse_args()\n"),
    ("    consumer = lc.Consumer(gate, tier=args.tier, on_fire=on_fire,\n",
     "    if args.grad:\n"
     "        import threading as _gth  # noqa: WPS433\n"
     "        import grad_watch as _gw  # noqa: WPS433  (box-flat, in prev2/)\n"
     "        _gkey = os.environ.get(\"HELIUS_API_KEY\")\n"
     "        _grpc = (\"https://mainnet.helius-rpc.com/?api-key=\" + _gkey) if _gkey else None\n"
     "        def _gwrite(rec):\n"
     "            with open(args.grad_out, \"a\") as fh:\n"
     "                fh.write(json.dumps(rec) + \"\\n\")\n"
     "        _gwatch = _gw.GradWatch(_gwrite, fetch_tx=(_gw.make_fetch_tx(_grpc) if _grpc else None),\n"
     "                                log=lambda s: print(s, flush=True))\n"
     "        _gorig = lc.Consumer.on_tx\n"
     "        def _gon_tx(self, slot, account_keys, instructions, fee_payer=None, *a, **k):\n"
     "            _gwatch.on_tx(slot, account_keys, instructions, fee_payer)\n"
     "            return _gorig(self, slot, account_keys, instructions, fee_payer, *a, **k)\n"
     "        lc.Consumer.on_tx = _gon_tx\n"
     "        _gth.Thread(target=_gwatch.run_background, daemon=True).start()\n"
     "        print(\"[grad] ON (measure only, never trades): decode check %s -> %s\" % (\n"
     "            \"on\" if _grpc else \"OFF (no HELIUS_API_KEY)\", args.grad_out), flush=True)\n"
     "    consumer = lc.Consumer(gate, tier=args.tier, on_fire=on_fire,\n"),
]
out = src
for old, new in edits:
    n = out.count(old)
    if n != 1:
        sys.exit("%s: anchor found %d times, nothing written:\n%s" % (path, n, old[:120]))
    out = out.replace(old, new)
if "import json" not in out or ("\nimport os" not in out and "import os," not in out and ", os" not in out):
    sys.exit("%s: runner doesn't import json/os at top level, nothing written" % path)
bak = "%s.bak-grad-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except py_compile.PyCompileError as e:
    shutil.copy2(bak, path)
    sys.exit("%s: compile failed, restored from %s: %s" % (path, bak, e))
print("%s: patched (backup %s)" % (path, bak))
PYEOF
