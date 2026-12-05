#!/bin/sh
# mom_patch.sh (12-05): early-momentum MEASURE trigger (copybot bucket: pool age <= 30 s, +5..+20% over 10 slots,
# holds 20/30/40) beside the dip (and clock) triggers in the prev2 runner. Needs dip_patch.sh + longwatch_patch.sh.
# Idempotent, anchored, backs up, byte-compiles, restores on a compile error. Fires are only logged, never traded.
#   run_localshred.py: --mom 1 (+ --mom-age/--mom-lo/--mom-hi/--mom-holds/--mom-out). The same DipFeed feeds
#                      mom_trigger.MomTrigger through clock_trigger.Fanout; dip fires and trades are unchanged.
# Usage: sh mom_patch.sh /root/ls/prev2/run_localshred.py   (mom_trigger.py + clock_trigger.py beside it)
set -e
RUNNER="${1:-/root/ls/prev2/run_localshred.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$RUNNER" <<'PYEOF'
import os, py_compile, shutil, sys, time

path = sys.argv[1]
marker = "--mom-holds"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker))
    sys.exit(0)
if "--dip-trade-age" not in src:
    sys.exit("%s: dip_patch.sh + longwatch_patch.sh are not applied, nothing written" % path)
for mod in ("mom_trigger.py", "clock_trigger.py"):
    if not os.path.exists(os.path.join(os.path.dirname(os.path.abspath(path)), mod)):
        sys.exit("%s missing beside the runner: copy it first, nothing written" % mod)
edits = [
    ("    ap.add_argument(\"--dip-out\", default=\"dip-fires.jsonl\", help=\"dip fires + their mid-to-mid results\")\n",
     "    ap.add_argument(\"--dip-out\", default=\"dip-fires.jsonl\", help=\"dip fires + their mid-to-mid results\")\n"
     "    ap.add_argument(\"--mom\", type=int, default=0, help=\"1 = early-momentum MEASURE trigger on the dip feed (12-05), never traded\")\n"
     "    ap.add_argument(\"--mom-age\", type=float, default=30.0, help=\"max seconds since the feed started watching the pool\")\n"
     "    ap.add_argument(\"--mom-lo\", type=float, default=0.05)\n"
     "    ap.add_argument(\"--mom-hi\", type=float, default=0.20)\n"
     "    ap.add_argument(\"--mom-holds\", default=\"20,30,40\")\n"
     "    ap.add_argument(\"--mom-out\", default=\"mom-fires.jsonl\", help=\"mom fires + their results per hold\")\n"),
    ("    args = ap.parse_args()\n",
     "    args = ap.parse_args()\n"
     "    if args.mom and not args.dip:\n"
     "        raise SystemExit(\"--mom runs on the dip feed: add --dip\")\n"),
    ("        dipfeed = _df.DipFeed(_df.ws_url_from_env(), _dfetch, _trig, is_armed=(arm.is_armed if arm else None),\n",
     "        _mtrig = None\n"
     "        if args.mom:\n"
     "            import clock_trigger as _ct2  # noqa: WPS433  (box-flat, in prev2/)\n"
     "            import mom_trigger as _mt  # noqa: WPS433\n"
     "            _nmom = {\"fires\": 0}\n"
     "            def _mwrite(rec):\n"
     "                with open(args.mom_out, \"a\") as fh:\n"
     "                    fh.write(json.dumps(rec) + \"\\n\")\n"
     "            def _mom_fire(f):\n"
     "                _nmom[\"fires\"] += 1\n"
     "                _mwrite(dict(f, kind=\"mom\", ts=__import__(\"time\").time()))\n"
     "                print(\"[mom #%d] %s N %s age %.1fs move10 %+.1f%% sol %.1f (measure only)\" % (\n"
     "                    _nmom[\"fires\"], f[\"pool\"][:8], f[\"slot\"], f[\"age_s\"], 100 * f[\"move10\"], f[\"sol\"] / 1e9), flush=True)\n"
     "            def _mom_result(r):\n"
     "                _mwrite(dict(r, kind=\"mom_mid\", ts=__import__(\"time\").time()))\n"
     "                print(\"[mom-mid] %s N %s net %s trap %s\" % (r[\"pool\"][:8], r[\"slot\"],\n"
     "                    \" \".join(\"h%s %+.2f%%\" % (h, 100 * v) for h, v in r[\"mid_net\"].items()), any(r[\"trap\"].values())), flush=True)\n"
     "            _mtrig = _mt.MomTrigger(_mom_fire, max_age_s=args.mom_age, lo=args.mom_lo, hi=args.mom_hi,\n"
     "                                    holds=tuple(int(x) for x in args.mom_holds.split(\",\")),\n"
     "                                    min_sol=int(args.dip_min_sol * 1e9), on_result=_mom_result)\n"
     "            _trig = _ct2.Fanout(_trig, _mtrig)\n"
     "            print(\"[mom] ON (measure only, never trades): age <= %.0fs, move10 %+.0f..%+.0f%%, holds %s, min %.0f SOL -> %s\" % (\n"
     "                args.mom_age, 100 * args.mom_lo, 100 * args.mom_hi, args.mom_holds, args.dip_min_sol, args.mom_out), flush=True)\n"
     "        dipfeed = _df.DipFeed(_df.ws_url_from_env(), _dfetch, _trig, is_armed=(arm.is_armed if arm else None),\n"),
    ("        _dth.Thread(target=dipfeed.run, daemon=True).start()\n",
     "        if _mtrig is not None:\n"
     "            _mtrig.age_of = dipfeed.age_s\n"
     "        _dth.Thread(target=dipfeed.run, daemon=True).start()\n"),
]
out = src
for old, new in edits:
    n = out.count(old)
    if n != 1:
        sys.exit("%s: anchor found %d times, nothing written:\n%s" % (path, n, old[:120]))
    out = out.replace(old, new)
bak = "%s.bak-mom-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except py_compile.PyCompileError as e:
    shutil.copy2(bak, path)
    sys.exit("%s: compile failed, restored from %s: %s" % (path, bak, e))
print("%s: patched (backup %s)" % (path, bak))
PYEOF
