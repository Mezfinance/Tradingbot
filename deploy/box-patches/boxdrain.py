"""Send the probe wallet's SOL to another wallet (12-05 shelve). Dry run by default; --apply sends.
Leaves KEEP_SOL (0.002) for the fee. Stop every runner first.
Usage: cd /root/ls && set -a; . ~/.shredenv; set +a; PYTHONPATH=/root/ls ~/sv/bin/python boxdrain.py --to ADDRESS [--apply]"""
import os, sys, time
import probe
import sandwich as S
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer

KEEP = 0.002
args = sys.argv[1:]
if "--to" not in args:
    sys.exit("usage: boxdrain.py --to ADDRESS [--apply]")
dest = args[args.index("--to") + 1]
try:
    dpk = Pubkey.from_string(dest)
except Exception:
    sys.exit("not a valid Solana address: %r" % dest)
ex = probe.JitoExecutor()
for _ in range(50):
    if ex.bh.get("v"):
        break
    time.sleep(0.1)
me = ex.me
if str(dpk) == str(me):
    sys.exit("destination is the box wallet itself")
bal = (S.rpc("getBalance", [me]) or {}).get("value", 0)
amt = bal - int(KEEP * 1e9)
print("from %s  balance %.6f SOL" % (me, bal / 1e9), flush=True)
print("to   %s  amount  %.6f SOL  (%s)" % (dpk, max(amt, 0) / 1e9, "APPLY" if "--apply" in args else "dry run: add --apply to send"), flush=True)
if amt <= 0:
    sys.exit("nothing to send")
if "--apply" in args:
    ix = transfer(TransferParams(from_pubkey=ex.kp.pubkey(), to_pubkey=dpk, lamports=amt))
    raw, sig = ex._bs([ix])
    ex._submit(raw, True)
    print("sent %s, waiting 15 s" % sig, flush=True)
    time.sleep(15)
    print("box wallet now %.6f SOL" % ((S.rpc("getBalance", [me]) or {}).get("value", 0) / 1e9), flush=True)
os._exit(0)
