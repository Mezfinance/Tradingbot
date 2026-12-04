#!/bin/sh
# clock_patch.sh (12-04): clock-buys MEASURE trigger beside the dip trigger in the prev2 runner. Needs dip_patch.sh
# applied first. Idempotent, anchored, backs up, byte-compiles, restores on a compile error.
#   run_localshred.py: --clock (+ --clock-lo/--clock-hold/--clock-out). With --dip, the same DipFeed (Helius WS vault
#                      reserves) also feeds clock_trigger.ClockTrigger through clock_trigger.Fanout; the dip trigger
#                      and its fires are unchanged. Clock fires are only logged (never sent to the executor).
# Usage: sh clock_patch.sh /root/ls/prev2/run_localshred.py   (clock_trigger.py must sit beside it)
set -e
RUNNER="${1:-/root/ls/prev2/run_localshred.py}"
PY="${PY:-$HOME/sv/bin/python}"
[ -x "$PY" ] || PY=python3
"$PY" - "$RUNNER" <<'PYEOF'
import py_compile, shutil, sys, time

path = sys.argv[1]
marker = "--clock-lo"
src = open(path).read()
if marker in src:
    print("%s: already patched (%s), skipping" % (path, marker))
    sys.exit(0)
if "--dip-size" not in src:
    sys.exit("%s: dip_patch.sh is not applied, nothing written" % path)
edits = [
    ("    ap.add_argument(\"--dip-out\", default=\"dip-fires.jsonl\", help=\"dip fires + their mid-to-mid results\")\n",
     "    ap.add_argument(\"--dip-out\", default=\"dip-fires.jsonl\", help=\"dip fires + their mid-to-mid results\")\n"
     "    ap.add_argument(\"--clock\", action=\"store_true\", help=\"clock-buys MEASURE trigger on the dip feed (12-04): 4 evenly spaced buy legs, never traded\")\n"
     "    ap.add_argument(\"--clock-lo\", type=float, default=0.02, help=\"min predicted leg (median of the 4 legs); 0.02 logs every 2%%+ setup\")\n"
     "    ap.add_argument(\"--clock-hold\", type=int, default=3)\n"
     "    ap.add_argument(\"--clock-out\", default=\"clock-fires.jsonl\", help=\"clock fires + their mid-to-mid results\")\n"),
    ("    args = ap.parse_args()\n",
     "    args = ap.parse_args()\n"
     "    if args.clock and not args.dip:\n"
     "        raise SystemExit(\"--clock runs on the dip feed: add --dip\")\n"),
    ("        dipfeed = _df.DipFeed(_df.ws_url_from_env(), _dfetch, _trig, is_armed=(arm.is_armed if arm else None),\n",
     "        if args.clock:\n"
     "            import clock_trigger as _ct  # noqa: WPS433  (box-flat, in prev2/)\n"
     "            _nclock = {\"fires\": 0}\n"
     "            def _cwrite(rec):\n"
     "                with open(args.clock_out, \"a\") as fh:\n"
     "                    fh.write(json.dumps(rec) + \"\\n\")\n"
     "            def _clock_fire(f):\n"
     "                _nclock[\"fires\"] += 1\n"
     "                _cwrite(dict(f, kind=\"clock\"))\n"
     "                print(\"[clock #%d] %s leg %s -> N %s g %d pred %.1f%% sol %.1f entry %s exit %s (measure only)\" % (\n"
     "                    _nclock[\"fires\"], f[\"pool\"][:8], f[\"leg_slot\"], f[\"slot\"], f[\"g\"], 100 * f[\"pred_impact\"],\n"
     "                    f[\"sol\"] / 1e9, f[\"entry_slot\"], f[\"exit_slot\"]), flush=True)\n"
     "            def _clock_result(r):\n"
     "                _cwrite(dict(r, kind=\"clock_mid\"))\n"
     "                print(\"[clock-mid] %s N %s pred %.1f%% next leg up %s mid net %+.2f%% trap %s leg_between %s\" % (\n"
     "                    r[\"pool\"][:8], r[\"slot\"], 100 * r[\"pred_impact\"], r[\"next_leg_up\"], 100 * r[\"mid_net\"],\n"
     "                    r[\"trap\"], r[\"leg_between\"]), flush=True)\n"
     "            _ctrig = _ct.ClockTrigger(_clock_fire, lo=args.clock_lo, min_sol=int(args.dip_min_sol * 1e9),\n"
     "                                      hold=args.clock_hold, on_result=_clock_result)\n"
     "            _trig = _ct.Fanout(_trig, _ctrig)\n"
     "            print(\"[clock] ON (measure only, never trades): 4 evenly spaced buy legs, predicted leg >= %.0f%%, hold %d, min %.0f SOL -> %s\" % (\n"
     "                100 * args.clock_lo, args.clock_hold, args.dip_min_sol, args.clock_out), flush=True)\n"
     "        dipfeed = _df.DipFeed(_df.ws_url_from_env(), _dfetch, _trig, is_armed=(arm.is_armed if arm else None),\n"),
]
out = src
for old, new in edits:
    n = out.count(old)
    if n != 1:
        sys.exit("%s: anchor found %d times, nothing written:\n%s" % (path, n, old[:120]))
    out = out.replace(old, new)
bak = "%s.bak-clock-%s" % (path, time.strftime("%Y%m%d%H%M%S"))
shutil.copy2(path, bak)
open(path, "w").write(out)
try:
    py_compile.compile(path, doraise=True)
except py_compile.PyCompileError as e:
    shutil.copy2(bak, path)
    sys.exit("%s: compile failed, restored from %s: %s" % (path, bak, e))
print("%s: patched (backup %s)" % (path, bak))
PYEOF
