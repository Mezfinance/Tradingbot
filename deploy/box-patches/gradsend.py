"""Send the graduation sniper wallet's SOL to another address (12-27, Jerome: 'send the remaining sol to ...').

Preview by default. Sends only with --send AND CONFIRM=1. A transfer cannot be undone.

  - Wallet: GRAD_KEY (default /root/grad_key.json), loaded as grad_probe.load_keypair does; the key is never printed.
  - RPC: $RPC from ~/.shredenv (main Helius key), else HELIUS_MAIN_KEY / HELIUS_API_KEY. Never printed.
  - Refuses while grad_arm.py / grad_probe.py / grad_crank.py runs, while grad-trade-open.json says a trade is open,
    or while the wallet holds any token balance > 0 (an unsold bag; --tokens-ok overrides).
  - Lists every other process that names the wallet key file or GRAD_KEY (cmdline or environ).
  - Amount = whole balance minus the 5,000-lamport fee (plain System transfer, no priority fee, no tip), so the
    wallet ends at 0 SOL. Empty token accounts, the durable nonce and the lookup table keep their own rent (listed,
    not touched).
  - Every send is logged to gradsend.jsonl before it goes out; a rerun settles an earlier unconfirmed send first,
    so a crash never sends twice. Waits for confirmation and prints the Solscan link + the balances after.

Box:
  cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; ~/sv/bin/python -u gradsend.py --to ADDRESS [--send]
"""
import base64
import json
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "gradsend.jsonl")
FEE_LAM = 5000
TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN22 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
BLOCK_PROCS = ("grad_arm.py", "grad_probe.py", "grad_crank.py")


def rpc_url():
    if os.environ.get("RPC"):
        return os.environ["RPC"]
    for k in ("HELIUS_MAIN_KEY", "HELIUS_API_KEY"):
        if os.environ.get(k):
            return "https://mainnet.helius-rpc.com/?api-key=" + os.environ[k]
    sys.exit("ABORT: no RPC in env (run: set -a; . ~/.shredenv; set +a)")


URL = None


def rpc(method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for i in range(4):
        try:
            req = urllib.request.Request(URL, body, {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as r:
                d = json.loads(r.read())
            if "error" in d:
                raise RuntimeError("%s: %s" % (method, d["error"]))
            return d.get("result")
        except Exception as e:          # noqa: BLE001
            if i == 3:
                raise RuntimeError("%s failed: %s" % (method, str(e)[:160]))
            time.sleep(1 + i)


def procs(key_path):
    """(blocking, others): processes that can use the wallet."""
    me, block, other = os.getpid(), [], []
    mine, q = {me}, me  # this process and its parent shells
    while q > 1:
        try:
            q = int(open("/proc/%d/stat" % q).read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        mine.add(q)
    for p in os.listdir("/proc"):
        if not p.isdigit() or int(p) in mine:
            continue
        try:
            cmd = open("/proc/%s/cmdline" % p, "rb").read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            continue
        if not cmd or "gradsend.py" in cmd:
            continue
        env = b""
        try:
            env = open("/proc/%s/environ" % p, "rb").read()
        except OSError:
            pass
        if any(b in cmd for b in BLOCK_PROCS):
            block.append("%s: %s" % (p, cmd[:140]))
        elif key_path in cmd or b"\0GRAD_KEY=" in b"\0" + env or "gradclose.py" in cmd:
            other.append("%s: %s" % (p, cmd[:140]))
    return block, other


def trade_flag():
    try:
        fl = json.load(open(os.path.join(HERE, "grad-trade-open.json")))
        return bool(fl.get("open")), time.time() - float(fl.get("t") or 0)
    except (OSError, ValueError):
        return None, None


def token_accounts(owner):
    out = []
    for prog in (TOKEN, TOKEN22):
        r = rpc("getTokenAccountsByOwner", [owner, {"programId": prog}, {"encoding": "jsonParsed",
                                                                           "commitment": "confirmed"}]) or {}
        for a in r.get("value") or []:
            try:
                info = a["account"]["data"]["parsed"]["info"]
                out.append((a["pubkey"], info["mint"], int(info["tokenAmount"]["amount"]),
                            info["tokenAmount"].get("uiAmountString"), a["account"]["lamports"]))
            except (KeyError, TypeError, ValueError):
                pass
    return out


def status(sig):
    v = ((rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}]) or {}).get("value") or [None])[0]
    if v and v.get("confirmationStatus") in ("confirmed", "finalized"):
        return "FAILED: %s" % v["err"] if v.get("err") else "CONFIRMED"
    return None


def read_log():
    rows = []
    if os.path.exists(LOG):
        for line in open(LOG):
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    return rows


def append_log(row):
    row["ts"] = time.time()
    with open(LOG, "a") as fh:
        fh.write(json.dumps(row) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def balance(addr):
    return int((rpc("getBalance", [addr, {"commitment": "confirmed"}]) or {}).get("value") or 0)


def main(argv):
    global URL
    args, flags, it = {}, set(), iter(argv)
    for a in it:
        if a in ("--send", "--tokens-ok"):
            flags.add(a)
        else:
            args[a] = next(it, None)
    if not args.get("--to"):
        sys.exit("usage: gradsend.py --to ADDRESS [--send] [--tokens-ok]")
    from solders.keypair import Keypair
    from solders.pubkey import Pubkey
    try:
        dest = Pubkey.from_string(args["--to"].strip())
    except Exception:          # noqa: BLE001
        sys.exit("ABORT: not a valid Solana address: %r" % args["--to"])
    kpath = os.environ.get("GRAD_KEY", "/root/grad_key.json")
    if not os.path.exists(kpath):
        sys.exit("ABORT: no sniper wallet key at %s" % kpath)
    dd = json.load(open(kpath))
    dd = dd[0] if isinstance(dd, list) and dd and isinstance(dd[0], list) else dd
    kp = Keypair.from_bytes(bytes(dd))
    me = str(kp.pubkey())
    if str(dest) == me:
        sys.exit("ABORT: destination is the sniper wallet itself")
    URL = rpc_url()

    rows = read_log()
    for r in [r for r in rows if r.get("ev") == "sending"]:
        if any(x.get("ev") == "done" and x.get("sig") == r["sig"] for x in rows):
            continue
        s = status(r["sig"])
        if s:
            append_log({"ev": "done", "sig": r["sig"], "status": s})
            print("earlier send %s: %s" % (r["sig"], s), flush=True)
        elif time.time() - r["ts"] < 120:
            sys.exit("ABORT: earlier send %s is under 2 min old and not confirmed yet; rerun in a minute" % r["sig"])
        else:
            append_log({"ev": "done", "sig": r["sig"], "status": "dropped (not found after 2 min)"})
            print("earlier send %s: dropped, never landed" % r["sig"], flush=True)

    block, other = procs(kpath)
    flag_open, flag_age = trade_flag()
    bal = balance(me)
    toks = token_accounts(me)
    held = [t for t in toks if t[2] > 0]
    lam = bal - FEE_LAM
    print("from        %s (sniper wallet, key %s)" % (me, kpath), flush=True)
    print("to          %s" % dest, flush=True)
    print("balance     %.9f SOL" % (bal / 1e9), flush=True)
    print("fee         %.9f SOL (base fee, no priority, no tip)" % (FEE_LAM / 1e9), flush=True)
    print("amount      %.9f SOL (wallet ends at 0 SOL)" % (max(lam, 0) / 1e9), flush=True)
    print("token accts %d (%d holding tokens; rent in them %.6f SOL, not touched)" % (
        len(toks), len(held), sum(t[4] for t in toks) / 1e9), flush=True)
    for t in held:
        print("  HOLDS     mint %s amount %s (account %s)" % (t[1], t[3], t[0]), flush=True)
    for name in ("grad_nonce.json", "grad_alt.json"):
        pth = os.path.join(HERE, name)
        if os.path.exists(pth):
            print("  note      %s exists: that account keeps its own rent (not touched)" % name, flush=True)
    print("sniper      %s" % ("RUNNING: " + " | ".join(block) if block else "not running"), flush=True)
    print("trade flag  %s" % ("none" if flag_open is None else "open %s (%.0f s old)" % (flag_open, flag_age)),
          flush=True)
    print("other users %s" % (" | ".join(other) if other else "none"), flush=True)
    if lam <= 0:
        sys.exit("nothing to send")
    if block:
        sys.exit("ABORT: the sniper is running; stop it first")
    if flag_open and flag_age is not None and flag_age < 60:
        sys.exit("ABORT: grad-trade-open.json says a trade is open")
    if held and "--tokens-ok" not in flags:
        sys.exit("ABORT: the wallet still holds tokens (an unsold bag?); sell first, or add --tokens-ok")
    if "--send" not in flags or os.environ.get("CONFIRM") != "1":
        print("PREVIEW ONLY: nothing sent (add --send and CONFIRM=1 to send)", flush=True)
        return

    from solders.hash import Hash
    from solders.message import Message
    from solders.system_program import TransferParams, transfer
    from solders.transaction import Transaction
    bh = rpc("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]
    bal = balance(me)                 # re-read right before signing
    lam = bal - FEE_LAM
    if lam <= 0:
        sys.exit("nothing to send")
    ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=dest, lamports=lam))
    tx = Transaction([kp], Message([ix], kp.pubkey()), Hash.from_string(bh["blockhash"]))
    raw, sig = base64.b64encode(bytes(tx)).decode(), str(tx.signatures[0])
    append_log({"ev": "sending", "sig": sig, "to": str(dest), "lamports": lam,
                "last_valid": bh.get("lastValidBlockHeight")})
    print("sending     %.9f SOL  sig %s" % (lam / 1e9, sig), flush=True)
    t0, res = time.time(), None
    while time.time() - t0 < 90:
        try:
            rpc("sendTransaction", [raw, {"encoding": "base64", "skipPreflight": False,
                                          "preflightCommitment": "confirmed", "maxRetries": 0}])
        except RuntimeError as e:
            print("send error  %s" % e, flush=True)
            if "insufficient" in str(e).lower() or "custom program error" in str(e).lower():
                res = "REFUSED by preflight"
                break
        time.sleep(2)
        res = status(sig)
        if res:
            break
        h = rpc("getBlockHeight", [{"commitment": "confirmed"}]) or 0
        if bh.get("lastValidBlockHeight") and isinstance(h, int) and h > bh["lastValidBlockHeight"]:
            res = "dropped (blockhash expired, nothing sent)"
            break
    if res:
        append_log({"ev": "done", "sig": sig, "status": res})
    print("result      %s  https://solscan.io/tx/%s" % (res or "unknown after 90 s (rerun to check)", sig), flush=True)
    print("after       sniper wallet %.9f SOL | %s %.9f SOL" % (balance(me) / 1e9, dest, balance(str(dest)) / 1e9),
          flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
