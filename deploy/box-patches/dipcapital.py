#!/usr/bin/env python3
"""dipcapital.py (12-12, Jerome funded the dip wallet with $100 from the funding drift account: "can you do the
accounting?"): the dip book's capital account on the Hetzner box, /root/ls/prev2/dip-capital.jsonl (append-only;
dipship.py ships it to the dashboard's Dip book tab: 'Capital in' and 'Book P&L vs capital' = wallet - capital in).

Never trades, never signs. Dry run unless --apply.

  show                                     rows, capital in, wallet balance now, book P&L vs capital
  add --sig SIG --usd 100 --src drift      a deposit read from the landed transfer: SOL = the wallet's lamport change
                                           in that tx (refuses a sig already in the ledger or one that didn't land)
  add --kind opening --sol 1.23 --ts 2026-12-11T01:30 --note "..."
                                           a row with no tx (opening capital); --kind withdraw for money taken out

Wallet: --wallet, else $DIPSHIP_WALLET, else the executor's own keypair via probe.py (needs PYTHONPATH=/root/ls; only
the public key is used). RPC: $RPC from ~/.shredenv, else the public mainnet RPC (the URL is never printed).
  cd /root/ls && set -a; . ~/.shredenv; set +a; PYTHONPATH=/root/ls ~/sv/bin/python prev2/dipcapital.py show
"""
import argparse
import calendar
import json
import os
import sys
import time
import urllib.request

LEDGER = "/root/ls/prev2/dip-capital.jsonl"
PUBLIC = "https://api.mainnet-beta.solana.com"


def rpc(method, params, url=None):
    url = url or os.environ.get("RPC") or PUBLIC
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json",
                                                          "User-Agent": "dipcapital/1"})
    with urllib.request.urlopen(req, timeout=20) as r:
        rep = json.load(r)
    if rep.get("error"):
        raise RuntimeError("rpc %s: %s" % (method, rep["error"].get("message")))
    return rep.get("result")


def wallet_addr(arg):
    if arg:
        return arg
    if os.environ.get("DIPSHIP_WALLET"):
        return os.environ["DIPSHIP_WALLET"]
    import probe                              # executor keypair: only its public key is read
    return str(probe.JitoExecutor().me)


def load(path):
    out = []
    try:
        for line in open(path):
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def summary(rows, bal):
    cin = usd = 0.0
    for r in rows:
        s = -1.0 if r.get("kind") == "withdraw" else 1.0
        cin += s * float(r.get("sol") or 0)
        usd += s * float(r.get("usd") or 0)
    return cin, usd, (bal - cin) if bal is not None else None


def tx_delta(sig, me, url=None):
    """(lamports the wallet gained in tx sig, block time, error) or raises if the tx can't be read."""
    tx = rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 0,
                                      "commitment": "confirmed"}], url)
    if not tx:
        raise RuntimeError("transaction not found (not landed yet, or wrong signature)")
    keys = tx["transaction"]["message"]["accountKeys"]
    keys = [k if isinstance(k, str) else k.get("pubkey") for k in keys]
    meta = tx["meta"]
    keys += (meta.get("loadedAddresses") or {}).get("writable", []) + (meta.get("loadedAddresses") or {}).get("readonly", [])
    if me not in keys:
        raise RuntimeError("the dip wallet %s is not in this transaction" % me)
    i = keys.index(me)
    return meta["postBalances"][i] - meta["preBalances"][i], tx.get("blockTime"), meta.get("err")


def parse_ts(s):
    if not s:
        return time.time()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return float(calendar.timegm(time.strptime(s, fmt)))
        except ValueError:
            pass
    sys.exit("bad --ts %r (use 2026-12-11T01:30, UTC)" % s)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=("show", "add"))
    ap.add_argument("--ledger", default=LEDGER)
    ap.add_argument("--wallet")
    ap.add_argument("--sig")
    ap.add_argument("--kind", choices=("deposit", "opening", "withdraw"), default="deposit")
    ap.add_argument("--sol", type=float)
    ap.add_argument("--usd", type=float)
    ap.add_argument("--src", default="")
    ap.add_argument("--note", default="")
    ap.add_argument("--ts")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    rows = load(a.ledger)
    if a.cmd == "show":
        me = wallet_addr(a.wallet)
        bal = (rpc("getBalance", [me, {"commitment": "confirmed"}]) or {}).get("value", 0) / 1e9
        print("wallet %s  balance %.6f SOL" % (me, bal))
        for r in rows:
            print("  %s  %-8s %10.6f SOL  %8s  %s %s" % (
                time.strftime("%Y-%m-%d %H:%M", time.gmtime(r.get("ts") or 0)), r.get("kind"), r.get("sol") or 0,
                "$%.2f" % r["usd"] if r.get("usd") is not None else "-", r.get("src") or "",
                (r.get("sig") or "")[:16] + (" " + r["note"] if r.get("note") else "")))
        cin, usd, pnl = summary(rows, bal)
        print("capital in %.6f SOL ($%.2f recorded)  book P&L vs capital %s" % (
            cin, usd, "%+.6f SOL" % pnl if (pnl is not None and rows) else "- (no rows yet)"))
        return 0
    # add
    if a.sig:
        if any(r.get("sig") == a.sig for r in rows):
            sys.exit("REFUSED: %s is already in the ledger" % a.sig[:16])
        if a.kind == "opening":
            sys.exit("an opening row has no tx: use --sol (and --ts) without --sig")
        me = wallet_addr(a.wallet)
        lam, bt, err = tx_delta(a.sig, me)
        if err:
            sys.exit("REFUSED: the transaction failed on chain (%s)" % (err,))
        if a.kind == "deposit" and lam <= 0:
            sys.exit("REFUSED: the wallet did not gain SOL in this tx (%+d lamports)" % lam)
        if a.kind == "withdraw" and lam >= 0:
            sys.exit("REFUSED: the wallet did not lose SOL in this tx (%+d lamports)" % lam)
        sol, ts = abs(lam) / 1e9, float(bt or time.time())
        if a.sol is not None and abs(a.sol - sol) > 1e-6:
            print("note: --sol %.6f ignored, the tx moved %.6f SOL" % (a.sol, sol))
    else:
        if a.sol is None or a.sol <= 0:
            sys.exit("give --sig (read from chain) or --sol X > 0")
        sol, ts = a.sol, parse_ts(a.ts)
    row = {"ts": ts, "kind": a.kind, "sol": round(sol, 9), "usd": a.usd, "src": a.src, "sig": a.sig, "note": a.note}
    print(("APPLY " if a.apply else "dry run (add --apply to write): ") + json.dumps(row))
    if a.apply:
        with open(a.ledger, "a") as fh:
            fh.write(json.dumps(row) + "\n")
        print("written to %s (%d rows)" % (a.ledger, len(rows) + 1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
