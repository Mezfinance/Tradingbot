"""Read-only (12-14): the last landed dip trade (or --pool PREFIX): its trades-log row, its runner log lines, then
trace_trade.py on-chain (our buy/sell txs with slots, pool SOL before/after = pull check).
Usage: cd /root/ls && set -a && . ~/.shredenv && set +a && PYTHONPATH=/root/ls ~/sv/bin/python -u prev2/lasttrade.py [--pool PREFIX]"""
import json, os, subprocess, sys, glob
D = "/root/ls/prev2"
args = sys.argv[1:]
pre = args[args.index("--pool") + 1] if "--pool" in args else None
rows = []
for l in open(os.path.join(D, "nojito-trades.jsonl")):
    try:
        r = json.loads(l)
    except Exception:
        continue
    if r.get("landed") and (pre is None or r.get("pool", "").startswith(pre)):
        rows.append(r)
if not rows:
    sys.exit("no landed trade found")
r = rows[-1]
keys = ("pool", "sig_slot", "send_slot", "buy_slot", "sig_to_buy", "land_slots", "hold_slots", "attempt", "exit_path",
        "late_buy", "true_net", "bal_delta_lam", "n_trades", "net_sol_run", "ts")
print("ROW", {k: r.get(k) for k in keys}, flush=True)
logs = sorted(glob.glob(os.path.join(D, "dip-measure*.log")), key=os.path.getmtime)[-2:]
out = subprocess.run(["grep", "-a", "-h", r["pool"][:8]] + logs, capture_output=True, text=True).stdout.splitlines()
print("== runner log lines for %s (%d)" % (r["pool"][:8], len(out)), flush=True)
for l in out[-30:]:
    print(l, flush=True)
print("== on-chain trace", flush=True)
sys.stdout.flush()
os.execv(sys.executable, [sys.executable, "-u", os.path.join(D, "trace_trade.py"), r["pool"], str(r["sig_slot"])])
