"""Read-only (12-14): the current run's trade table, then the slot-5 trade (hold_slots >= 5; else the worst wallet delta; or --pool PREFIX): its trades-log row, its runner log lines, then
trace_trade.py on-chain (our buy/sell txs with slots, pool SOL before/after = pull check).
Usage: cd /root/ls && set -a && . ~/.shredenv && set +a && PYTHONPATH=/root/ls ~/sv/bin/python -u prev2/lasttrade.py [--pool PREFIX]"""
import json, os, subprocess, sys, glob
D = "/root/ls/prev2"
args = sys.argv[1:]
pre = args[args.index("--pool") + 1] if "--pool" in args else None
allrows = []
for l in open(os.path.join(D, "nojito-trades.jsonl")):
    try:
        allrows.append(json.loads(l))
    except Exception:
        continue
if not allrows:
    sys.exit("trades log empty")
# current run = rows after the last n_trades reset to 1 (n_trades restarts per run)
st = max([i for i, r in enumerate(allrows) if r.get("n_trades") == 1] or [0])
run = allrows[st:]
f = lambda v, fmt="%s": (fmt % v) if v is not None else "-"
print("== run: %d rows (file %d), net_sol_run now %s" % (len(run), len(allrows), run[-1].get("net_sol_run")), flush=True)
print("   #  pool      landed send_slot  land hold exit_path   true_net   bal_delta_SOL", flush=True)
for r in run:
    flag = "  <== hold>=5" if (r.get("hold_slots") or 0) >= 5 else ("  <== big loss" if (r.get("true_net") or 0) < -0.05 else "")
    if r is run[-1] or flag or len(run) <= 15 or r in run[-8:]:
        print("  %3s %-9s %-6s %-10s %4s %4s %-10s %9s %12s%s" % (
            r.get("n_trades"), r.get("pool", "")[:8], r.get("landed"), r.get("send_slot"), r.get("land_slots"),
            r.get("hold_slots"), r.get("exit_path"), f(r.get("true_net"), "%+.4f"),
            f((r.get("bal_delta_lam") or 0) / 1e9 if r.get("bal_delta_lam") is not None else None, "%+.5f"), flag), flush=True)
if pre:
    rows = [r for r in allrows if r.get("pool", "").startswith(pre)]
else:
    rows = [r for r in run if (r.get("hold_slots") or 0) >= 5]
    if not rows:
        rows = sorted(run, key=lambda r: (r.get("bal_delta_lam") if r.get("bal_delta_lam") is not None else 0))[:1]
        print("== no hold>=5 row in this run; tracing the worst trade by wallet delta", flush=True)
if not rows:
    sys.exit("no matching trade found")
r = rows[-1]
keys = ("pool", "sig_slot", "send_slot", "buy_slot", "sig_to_buy", "land_slots", "hold_slots", "attempt", "exit_path",
        "late_buy", "true_net", "gross", "bal_delta_lam", "n_trades", "net_sol_run", "ts")
print("ROW", {k: r.get(k) for k in keys}, flush=True)
print("FULL ROW", json.dumps(r, sort_keys=True), flush=True)
logs = sorted(glob.glob(os.path.join(D, "dip-measure*.log")), key=os.path.getmtime)[-2:]
# -A 14: the [sell] blind ... resent N -> status line names the sig, not the pool (12-15)
out = subprocess.run(["grep", "-a", "-h", "-A", "14", r["pool"][:8]] + logs, capture_output=True, text=True).stdout.splitlines()
print("== runner log lines for %s (%d)" % (r["pool"][:8], len(out)), flush=True)
for l in out[-80:]:
    print(l, flush=True)
print("== on-chain trace", flush=True)
sys.stdout.flush()
os.execv(sys.executable, [sys.executable, "-u", os.path.join(D, "trace_trade.py"), r["pool"], str(r["sig_slot"])])
