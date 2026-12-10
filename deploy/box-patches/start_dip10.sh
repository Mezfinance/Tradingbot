#!/bin/bash
# start_dip10.sh (12-10): start the prev2 dip runner for the no-Jito dip test (hold DIP_HOLD slots, default 4;
# Jerome 12-10: hold 10 never, max 2-4 slots; the measure at hold 4 also logs holds 1-3 as net_h1..net_h3) with BOTH env files loaded:
# ~/.shredenv (RPC, WS_ENDPOINT, shred proxy) + HELIUS_API_KEY taken from the one line in ~/.bashrc (--arm needs it;
# ~/.bashrc is not read by non-interactive ssh). Prints what it did either way; never prints a key.
# Measure only unless extra flags are passed (the arm step adds --fire and env such as CONFIRM=1 in front).
#   bash /root/ls/prev2/start_dip10.sh            # measure: 20%+ drops, hold 4 (dipsum shows 2/3/4), act10 >= 6, 0.5% of pool
#   CONFIRM=1 ... bash /root/ls/prev2/start_dip10.sh --fire   # armed (Jerome only)
cd /root/ls/prev2 || { echo "FAIL: no /root/ls/prev2"; exit 1; }
if pgrep -f '[r]un_localshred.py' > /dev/null; then
    echo "FAIL: a run_localshred.py is already running (stop it first):"; pgrep -fa '[r]un_localshred.py'; exit 1
fi
set -a; . ~/.shredenv; set +a
if [ -z "$HELIUS_API_KEY" ]; then
    eval "$(grep -E '^[[:space:]]*(export[[:space:]]+)?HELIUS_API_KEY=' ~/.bashrc | tail -n 1)"
    export HELIUS_API_KEY
fi
[ -n "$HELIUS_API_KEY" ] && echo "env: HELIUS_API_KEY set (${#HELIUS_API_KEY} chars)" || { echo "FAIL: HELIUS_API_KEY not found in ~/.shredenv or ~/.bashrc"; exit 1; }
[ -n "$RPC" ] && echo "env: RPC set" || { echo "FAIL: RPC not set by ~/.shredenv"; exit 1; }
TS=$(date -u +%Y%m%d-%H%M%S)
for f in dip-fires.jsonl dip-measure.log; do [ -s "$f" ] && mv "$f" "${f%.*}-old-$TS.${f##*.}" && echo "moved old $f aside"; done
PYTHONPATH=/root/ls nohup ~/sv/bin/python -u run_localshred.py --gate gate_single_sdd.json --arm --dip \
    --out ls-fires-dip.jsonl --dip-lo 0.2 --dip-hi 1.0 --dip-hold ${DIP_HOLD:-4} --dip-size 0.005 --dip-trade-act10 6 "$@" \
    > dip-measure.log 2>&1 &
echo "started pid $! (flags: ${*:-measure only}); checking in 30 s ..."
sleep 30
if pgrep -f '[r]un_localshred.py' > /dev/null; then echo "RUNNING:"; pgrep -fa '[r]un_localshred.py' | cut -c1-200; else echo "FAIL: runner exited"; fi
echo "--- last log lines ---"; tail -n 15 dip-measure.log
