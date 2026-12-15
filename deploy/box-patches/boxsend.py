"""Send SOL from the box wallet (the probe.py key brokbuy.py trades with) to another address, e.g. a Bitget
SOL deposit address (12-14, Jerome). Dry run unless --send AND CONFIRM=1.

Refuses while brokbuy.py is running or the wallet still holds BROK (--force overrides). Leaves KEEP_SOL for fees
and rent. Plain System transfer, sent to Helius staked RPC with a resend loop; no Jito, no tip.
Every send is written to boxsend.jsonl BEFORE it goes out; a rerun first checks any unconfirmed earlier send,
so a crash mid-send never sends twice.

Usage (box):
  cd /root/ls && set -a; . ~/.shredenv; set +a; PYTHONPATH=/root/ls:/root/ls/prev2 ~/sv/bin/python prev2/boxsend.py --to ADDRESS [--amount SOL] [--send] [--force]
"""
import json, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import brokbuy as B                      # Chain (key, Helius staked url, rpc), http_json, MINT

KEEP_SOL = 0.005
LOG = os.environ.get("BOXSEND_LOG", os.path.join(HERE, "boxsend.jsonl"))


def brokbuy_running():
    me = os.getpid()
    for p in os.listdir("/proc"):
        if not p.isdigit() or int(p) == me:
            continue
        try:
            with open("/proc/%s/cmdline" % p, "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode(errors="replace")
        except Exception:
            continue
        if "brokbuy.py" in cmd and "boxsend" not in cmd:
            return "%s: %s" % (p, cmd.strip()[:160])
    return None


def brok_held(ch):
    r = ch.rpc("getTokenAccountsByOwner", [ch.me, {"mint": B.MINT}, {"encoding": "jsonParsed"}]) or {}
    tot = 0
    for a in r.get("value") or []:
        try:
            tot += int(a["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])
        except Exception:
            pass
    return tot / 10 ** ch.dec


def read_log():
    rows = []
    if os.path.exists(LOG):
        with open(LOG) as fh:
            for line in fh:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    return rows


def append_log(row):
    row["ts"] = time.time()
    with open(LOG, "a") as fh:
        fh.write(json.dumps(row) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def status(ch, sig):
    v = ((ch.rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}]) or {}).get("value") or [None])[0]
    if v and v.get("confirmationStatus") in ("confirmed", "finalized"):
        return "failed: %s" % v["err"] if v.get("err") else "confirmed"
    return None


def main(argv):
    args, flags = {}, set()
    it = iter(argv)
    for a in it:
        if a in ("--send", "--force"):
            flags.add(a)
        else:
            args[a] = next(it, None)
    from solders.pubkey import Pubkey
    if not args.get("--to"):
        sys.exit("usage: boxsend.py --to ADDRESS [--amount SOL] [--send] [--force]")
    try:
        dest = Pubkey.from_string(args["--to"].strip())
    except Exception:
        sys.exit("ABORT: not a valid Solana address: %r" % args["--to"])
    ch = B.Chain()
    if str(dest) == ch.me:
        sys.exit("ABORT: destination is the box wallet itself")

    # an earlier send that never showed as confirmed: settle it first, never send twice
    pend = [r for r in read_log() if r.get("ev") == "sending" and not any(
        x.get("ev") == "done" and x.get("sig") == r["sig"] for x in read_log())]
    for r in pend:
        s = status(ch, r["sig"])
        if s:
            append_log({"ev": "done", "sig": r["sig"], "status": s})
            print("earlier send %s: %s" % (r["sig"], s), flush=True)
        elif time.time() - r["ts"] < 120:
            sys.exit("ABORT: earlier send %s (%.6f SOL) is under 2 min old and not confirmed yet; rerun in a minute"
                     % (r["sig"], r["lamports"] / 1e9))
        else:
            append_log({"ev": "done", "sig": r["sig"], "status": "dropped (not found after 2 min)"})
            print("earlier send %s: dropped, never landed" % r["sig"], flush=True)

    bal = ch.sol_balance()
    brok = brok_held(ch)
    run = brokbuy_running()
    want = float(args["--amount"]) if args.get("--amount") else bal - KEEP_SOL
    want = min(want, bal - KEEP_SOL)
    lam = int(want * 1e9)
    print("from    %s" % ch.me, flush=True)
    print("balance %.6f SOL   BROK held %.6g" % (bal, brok), flush=True)
    print("brokbuy %s" % ("RUNNING (%s)" % run if run else "not running"), flush=True)
    print("to      %s" % dest, flush=True)
    print("amount  %.6f SOL  (keeps %.3f SOL for fees/rent)" % (max(lam, 0) / 1e9, KEEP_SOL), flush=True)
    if lam <= 0:
        sys.exit("nothing to send")
    if (run or brok > 0) and "--force" not in flags:
        sys.exit("ABORT: brokbuy is running or the wallet still holds BROK; stop it / sell first, or add --force")
    if "--send" not in flags or os.environ.get("CONFIRM") != "1":
        print("DRY RUN: nothing sent (add --send and CONFIRM=1 to send)", flush=True)
        return

    import base64
    from solders.hash import Hash
    from solders.message import Message
    from solders.system_program import TransferParams, transfer
    from solders.transaction import Transaction
    bh = ch.rpc("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]
    ix = transfer(TransferParams(from_pubkey=ch.kp.pubkey(), to_pubkey=dest, lamports=lam))
    tx = Transaction([ch.kp], Message([ix], ch.kp.pubkey()), Hash.from_string(bh["blockhash"]))
    raw, sig = base64.b64encode(bytes(tx)).decode(), str(tx.signatures[0])
    append_log({"ev": "sending", "sig": sig, "to": str(dest), "lamports": lam,
                "last_valid": bh.get("lastValidBlockHeight")})
    print("sending %s" % sig, flush=True)
    t0, res = time.time(), None
    while time.time() - t0 < 90:
        try:
            B.http_json(ch.send_url, {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                                      "params": [raw, {"encoding": "base64", "skipPreflight": True,
                                                       "maxRetries": 0}]}, timeout=5)
        except Exception as e:
            print("send error %r" % (e,), flush=True)
        time.sleep(2)
        res = status(ch, sig)
        if res:
            break
        h = ch.rpc("getBlockHeight", []) or 0
        if bh.get("lastValidBlockHeight") and isinstance(h, int) and h > bh["lastValidBlockHeight"]:
            res = "dropped (blockhash expired)"
            break
    if res:
        append_log({"ev": "done", "sig": sig, "status": res})
    print("result  %s  https://solscan.io/tx/%s" % (res or "unknown after 90 s (rerun to check)", sig), flush=True)
    print("box wallet now %.6f SOL" % ch.sol_balance(), flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
