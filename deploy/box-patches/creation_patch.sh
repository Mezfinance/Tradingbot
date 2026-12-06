#!/bin/sh
# creation_patch.sh (12-06): pool-creation MEASURE watch for the same-slot landing test, in the prev2 runner.
# Idempotent, anchored, backs up, byte-compiles, restores on a compile error. Never trades: it only taps the shred
# consumer's on_tx stream with creation_watch.CreationWatch and writes create / verify records.
#   run_localshred.py: --creation 1 [--creation-out creation-events.jsonl] [--creation-all 1 = graduations too]
# Needs creation_watch.py and pumpswap.py beside the runner, and $HELIUS_API_KEY (research key) in the env for
# the layout check (a confirmed getAccountInfo of each new pool 5 s after creation).
# Usage: sh creation_patch.sh /root/ls/prev2/run_localshred.py
set -e
RUNNER="${1:-/root/ls/prev2/run_localshred.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$RUNNER" <<'PYEOF'
import os, py_compile, shutil, subprocess, sys, time

path = sys.argv[1]
marker = "--creation-out"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker))
    sys.exit(0)
here = os.path.dirname(os.path.abspath(path))
for mod in ("creation_watch.py", "pumpswap.py", "localshred_consumer.py"):
    if not os.path.exists(os.path.join(here, mod)):
        sys.exit("%s missing beside the runner: copy it first, nothing written" % mod)
# the prev2 runner finds the shred modules beside it or one level up (/root/ls): check with the same path
env = dict(os.environ, PYTHONPATH=os.pathsep.join([here, os.path.dirname(here)] +
                                                   [p for p in [os.environ.get("PYTHONPATH")] if p]))
chk = subprocess.run([sys.executable, "-c",
                      "import localshred_consumer as lc, creation_watch as cw, pumpswap as ps, frontrun_live as fl\n"
                      "print('consumer', lc.__file__, '| frontrun_live', fl.__file__)\n"
                      "for a in ('classify_instruction', 'is_handmade', 'PROGRAM', 'WSOL', 'Consumer'):\n"
                      "    getattr(lc, a)\n"
                      "assert cw.ps is not None and ps.parse_pool\n"
                      "print('imports ok', cw.CREATE_POOL.hex())"], cwd=here, env=env, capture_output=True, text=True)
if chk.returncode != 0:
    sys.exit("box modules don't import cleanly, nothing written:\n" + chk.stderr[-800:])
print(chk.stdout.strip())
edits = [
    ("    args = ap.parse_args()\n",
     "    ap.add_argument(\"--creation\", type=int, default=0, help=\"1 = pool-creation MEASURE watch (12-06), never trades\")\n"
     "    ap.add_argument(\"--creation-out\", default=\"creation-events.jsonl\", help=\"creation + layout-check records\")\n"
     "    ap.add_argument(\"--creation-all\", type=int, default=0, help=\"1 = also graduations (default hand-made only)\")\n"
     "    args = ap.parse_args()\n"),
    ("    consumer = lc.Consumer(gate, tier=args.tier, on_fire=on_fire,\n",
     "    if args.creation:\n"
     "        import base64 as _cb64, threading as _cth, urllib.request as _cur  # noqa: WPS433\n"
     "        import creation_watch as _cw  # noqa: WPS433  (box-flat, in prev2/)\n"
     "        _ckey = os.environ.get(\"HELIUS_API_KEY\")\n"
     "        _crpc = (\"https://mainnet.helius-rpc.com/?api-key=\" + _ckey) if _ckey else None\n"
     "        def _cfetch(pool):\n"
     "            body = json.dumps({\"jsonrpc\": \"2.0\", \"id\": 1, \"method\": \"getAccountInfo\",\n"
     "                               \"params\": [pool, {\"encoding\": \"base64\", \"commitment\": \"confirmed\"}]}).encode()\n"
     "            req = _cur.Request(_crpc, data=body, headers={\"Content-Type\": \"application/json\"})\n"
     "            r = json.load(_cur.urlopen(req, timeout=8))\n"
     "            val = (r.get(\"result\") or {}).get(\"value\")\n"
     "            return _cb64.b64decode(val[\"data\"][0]) if val else None\n"
     "        _clock_w = _cth.Lock()\n"
     "        def _cwrite(rec):\n"
     "            with _clock_w, open(args.creation_out, \"a\") as fh:\n"
     "                fh.write(json.dumps(rec) + \"\\n\")\n"
     "        _cwatch = _cw.CreationWatch(_cwrite, fetch=(_cfetch if _crpc else None),\n"
     "                                    log=lambda s: print(s, flush=True), handmade_only=not args.creation_all)\n"
     "        _corig = lc.Consumer.on_tx\n"
     "        def _con_tx(self, slot, account_keys, instructions, fee_payer=None, *a, **k):\n"
     "            _cwatch.on_tx(slot, account_keys, instructions, fee_payer)\n"
     "            return _corig(self, slot, account_keys, instructions, fee_payer, *a, **k)\n"
     "        lc.Consumer.on_tx = _con_tx\n"
     "        if _crpc:\n"
     "            _cth.Thread(target=_cwatch.verify_loop, daemon=True).start()\n"
     "        print(\"[creation] ON (measure only, never trades): %s, layout check %s -> %s\" % (\n"
     "            \"all pools\" if args.creation_all else \"hand-made only\", \"on\" if _crpc else \"OFF (no HELIUS_API_KEY)\",\n"
     "            args.creation_out), flush=True)\n"
     "    consumer = lc.Consumer(gate, tier=args.tier, on_fire=on_fire,\n"),
]
out = src
for old, new in edits:
    n = out.count(old)
    if n != 1:
        sys.exit("%s: anchor found %d times, nothing written:\n%s" % (path, n, old[:120]))
    out = out.replace(old, new)
if "import json" not in out or "\nimport os" not in out and "import os," not in out and ", os" not in out:
    sys.exit("%s: runner doesn't import json/os at top level, nothing written" % path)
bak = "%s.bak-creation-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except py_compile.PyCompileError as e:
    shutil.copy2(bak, path)
    sys.exit("%s: compile failed, restored from %s: %s" % (path, bak, e))
print("%s: patched (backup %s)" % (path, bak))
PYEOF
