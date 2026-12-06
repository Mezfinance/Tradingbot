#!/bin/sh
# creation_probe_patch.sh (12-06): LIVE creation-slot probe in the prev2 runner, on top of creation_patch.sh.
# REAL MONEY only with --creation-fire 1 AND CONFIRM=1 in the env; otherwise decisions are logged, nothing is sent.
# Idempotent, anchored on creation_patch.sh's own lines, backs up, byte-compiles, restores on a compile error.
#   run_localshred.py --creation 1 --creation-probe 1 [--creation-fire 1] [--creation-model creation_model.json]
#                     [--creation-probe-out creation-probe.jsonl]
# Needs creation_probe.py, creation_watch.py (12-06 22:xx or later: on_mint hook) and pumpswap.py beside the runner,
# HELIUS_MAIN_KEY in the env (~/.shredenv) and the wallet at $KEY (default /root/sandwich_key.json).
# Usage: sh creation_probe_patch.sh /root/ls/prev2/run_localshred.py
set -e
RUNNER="${1:-/root/ls/prev2/run_localshred.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$RUNNER" <<'PYEOF'
import os, py_compile, shutil, subprocess, sys, time

path = sys.argv[1]
marker = "--creation-probe-out"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker))
    sys.exit(0)
if "--creation-out" not in src:
    sys.exit("%s: creation_patch.sh not applied yet (no --creation-out), nothing written" % path)
here = os.path.dirname(os.path.abspath(path))
for mod in ("creation_probe.py", "creation_watch.py", "pumpswap.py"):
    if not os.path.exists(os.path.join(here, mod)):
        sys.exit("%s missing beside the runner: copy it first, nothing written" % mod)
env = dict(os.environ, PYTHONPATH=os.pathsep.join([here, os.path.dirname(here)] +
                                                   [p for p in [os.environ.get("PYTHONPATH")] if p]))
chk = subprocess.run([sys.executable, "-c",
                      "import creation_probe as cp, creation_watch as cw\n"
                      "from solders.system_program import advance_nonce_account, create_nonce_account\n"
                      "assert hasattr(cw, 'TOKEN_PROGRAMS'), 'creation_watch.py is the old copy (no on_mint): copy the new one'\n"
                      "print('imports ok, probe', cp.__file__)"], cwd=here, env=env, capture_output=True, text=True)
if chk.returncode != 0:
    sys.exit("box modules don't import cleanly, nothing written:\n" + chk.stderr[-800:])
print(chk.stdout.strip())
edits = [
    ("    ap.add_argument(\"--creation-all\", type=int, default=0, help=\"1 = also graduations (default hand-made only)\")\n",
     "    ap.add_argument(\"--creation-all\", type=int, default=0, help=\"1 = also graduations (default hand-made only)\")\n"
     "    ap.add_argument(\"--creation-probe\", type=int, default=0, help=\"1 = live creation probe (decisions logged)\")\n"
     "    ap.add_argument(\"--creation-fire\", type=int, default=0, help=\"1 + CONFIRM=1 = REAL MONEY creation buys\")\n"
     "    ap.add_argument(\"--creation-model\", default=\"creation_model.json\", help=\"creation_filter.py --export-model\")\n"
     "    ap.add_argument(\"--creation-probe-out\", default=\"creation-probe.jsonl\", help=\"probe decisions + trades\")\n"),
    ("        lc.Consumer.on_tx = _con_tx\n",
     "        lc.Consumer.on_tx = _con_tx\n"
     "        if args.creation_probe:\n"
     "            import creation_probe as _cp  # noqa: WPS433  (box-flat, in prev2/)\n"
     "            _cprobe = _cp.CreationProbe.from_env(args.creation_model, fire=bool(args.creation_fire),\n"
     "                                                 out=args.creation_probe_out, log=lambda s: print(s, flush=True))\n"
     "            _cwatch.on_create = _cprobe.on_create\n"
     "            _cwatch.on_mint = _cprobe.on_mint\n"),
]
out = src
for old, new in edits:
    n = out.count(old)
    if n != 1:
        sys.exit("%s: anchor found %d times, nothing written:\n%s" % (path, n, old[:120]))
    out = out.replace(old, new)
bak = "%s.bak-cprobe-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except py_compile.PyCompileError as e:
    shutil.copy2(bak, path)
    sys.exit("%s: compile failed, restored from %s: %s" % (path, bak, e))
print("%s: patched (backup %s)" % (path, bak))
PYEOF
