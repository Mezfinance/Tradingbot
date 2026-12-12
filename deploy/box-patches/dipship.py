#!/usr/bin/env python3
"""dipship.py (12-11, Jerome: box trades/fires on the Supermeme dashboard): ship the dip runner's files from the
Hetzner box to the supermeme app, which shows them on the dashboard's Supermeme -> Box dip runner tab.

READ-ONLY on the box: it only reads the runner's files and never touches the runner (no signals, no restarts, no
writes in /root/ls). Stdlib only. One copy at a time (flock on /tmp/dipship.lock). Runs niced.

Files (in --dir, default /root/ls/prev2):
  fires  = dip-fires.jsonl          (+ dip-fires-old-*.jsonl: finished if the server already holds part of them,
                                       or all of them with --backfill)
  trades = nojito-trades.jsonl
  log    = dip-measure.log          (first ship of a new log sends its last 256 KB, then every new line)
  capital = dip-capital.jsonl       (12-12: the dip book's deposits / withdrawals, written by dipcapital.py)

Every POLL_S seconds it asks the server how far it holds each file (by ident = inode + hash of the first bytes, so the
start script moving a file aside starts a new segment) and POSTs the new complete lines in chunks of <= 256 KB to
$DIPSHIP_URL (default https://supermeme.fly.dev/api/boxdip/ingest) with header X-Box-Token. The token comes from
$DIPSHIP_TOKEN or the file ~/.dipship_token (chmod 600); it is never printed. A heartbeat carries the
run_localshred.py command lines (flags only; keys live in the env, not on the command line) so the page shows
whether the runner is up and armed.

  nohup ~/sv/bin/python -u /root/ls/prev2/dipship.py > /root/ls/prev2/dipship.log 2>&1 &
  ~/sv/bin/python /root/ls/prev2/dipship.py --once        # one pass, prints what it sent, exits
"""
import argparse
import fcntl
import glob
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

CHUNK = 256 * 1024
POLL_S = 5.0
LOG_TAIL = 256 * 1024


def ident(path):
    """inode + hash of the first line (at most 256 bytes): stable while the file grows, new when the start script
    moves the file aside and a fresh one begins. None until the file has a first complete line."""
    st = os.stat(path)
    with open(path, "rb") as fh:
        head = fh.read(256)
    cut = head.find(b"\n")
    if cut < 0 and len(head) < 256:
        return None
    return "%d-%s" % (st.st_ino, hashlib.md5(head[:cut + 1] if cut >= 0 else head).hexdigest()[:12])


def token():
    t = os.environ.get("DIPSHIP_TOKEN", "").strip()
    if not t:
        try:
            with open(os.path.expanduser("~/.dipship_token")) as fh:
                t = fh.read().strip()
        except OSError:
            t = ""
    return t


def procs():
    out = []
    for p in glob.glob("/proc/[0-9]*/cmdline"):
        try:
            with open(p, "rb") as fh:
                c = fh.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        except OSError:
            continue
        if "run_localshred.py" in c and "dipship" not in c:
            out.append(c[:300])
    return out


WALLET_S = 60.0


def sol_balance(rpc, addr):
    """Public address only: getBalance on the RPC (default the public mainnet RPC). None on any failure."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getBalance",
                       "params": [addr, {"commitment": "confirmed"}]}).encode()
    req = urllib.request.Request(rpc, data=body, headers={"Content-Type": "application/json", "User-Agent": "dipship/1"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)["result"]["value"] / 1e9
    except Exception:  # noqa: BLE001
        return None


class Shipper:
    def __init__(self, url, tok, d, backfill=False, verbose=False, wallet=None, rpc=None):
        self.url, self.tok, self.d, self.backfill, self.verbose = url, tok, d, backfill, verbose
        self.wallet, self.rpc, self.bal, self._bal_t = wallet, rpc or "https://api.mainnet-beta.solana.com", None, 0.0
        self.known = {}          # name -> {ident: offset} as the server last reported
        self.sent = 0

    def post(self, name, ident_, start, data, status=None):
        body = {"name": name, "ident": ident_, "start": start, "data": data}
        if status is not None:
            body["status"] = status
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Box-Token": self.tok,
                                              "User-Agent": "dipship/1"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                rep = json.load(r)
        except urllib.error.HTTPError as e:
            try:
                rep = json.load(e)
            except ValueError:
                rep = {}
            if e.code != 409:
                raise RuntimeError("HTTP %d %s" % (e.code, rep.get("error", "")))
        self.known[name] = rep.get("known") or {}
        return rep

    def files(self, name):
        cur = {"fires": "dip-fires.jsonl", "trades": "nojito-trades.jsonl", "log": "dip-measure.log",
               "capital": "dip-capital.jsonl"}[name]
        out = []
        if name == "fires":
            for p in sorted(glob.glob(os.path.join(self.d, "dip-fires-old-*.jsonl"))):
                out.append((p, False))
        out.append((os.path.join(self.d, cur), True))
        return out

    def ship_file(self, name, path, current):
        try:
            if os.path.getsize(path) == 0:
                return 0
            idn = ident(path)
        except OSError:
            return 0
        if idn is None:
            return 0
        known = self.known.get(name)
        if known is None:
            self.post(name, idn, 0, "")
            known = self.known.get(name, {})
        off = known.get(idn)
        if off is None:
            if not current and not self.backfill:
                return 0                                   # an old rotated file the server never saw: skip
            off = 0
        size = os.path.getsize(path)
        if off is None or off > size:
            return 0
        n = 0
        with open(path, "rb") as fh:
            if known.get(idn) is None and name == "log" and size > LOG_TAIL:
                fh.seek(size - LOG_TAIL)
                fh.readline()                              # start on a full line
                off = fh.tell()
            while off < size:
                fh.seek(off)
                raw = fh.read(min(CHUNK, size - off))
                cut = raw.rfind(b"\n")
                if cut < 0:
                    break                                  # no complete line yet
                raw = raw[:cut + 1]
                rep = self.post(name, idn, off, raw.decode("utf-8", "replace"))
                new = rep.get("offset")
                if new is None or new <= off:
                    break
                n += new - off
                off = new
        return n

    def pass_once(self):
        sent = {}
        for name in ("fires", "trades", "log", "capital"):
            for path, current in self.files(name):
                b = self.ship_file(name, path, current)
                if b:
                    sent[os.path.basename(path)] = b
        st = {"box_ts": time.time(), "procs": procs(),
              "sizes": {os.path.basename(p): (os.path.getsize(p) if os.path.exists(p) else None)
                        for n in ("fires", "trades", "log") for p, c in self.files(n) if c}}
        if self.wallet:
            if time.time() - self._bal_t >= WALLET_S:
                b = sol_balance(self.rpc, self.wallet)
                self._bal_t = time.time()
                if b is not None:
                    self.bal = (b, self._bal_t)
            st["wallet"] = {"addr": self.wallet, "sol": self.bal[0] if self.bal else None,
                            "ts": self.bal[1] if self.bal else None}
        cur_log = os.path.join(self.d, "dip-measure.log")
        try:
            hb = ident(cur_log) or "none"
        except OSError:
            hb = "none"
        self.post("log", hb, 0, "", status=st)
        return sent


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--url", default=os.environ.get("DIPSHIP_URL", "https://supermeme.fly.dev/api/boxdip/ingest"))
    ap.add_argument("--dir", default="/root/ls/prev2")
    ap.add_argument("--backfill", action="store_true", help="also ship old dip-fires-old-*.jsonl files")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--wallet", default=os.environ.get("DIPSHIP_WALLET"),
                    help="the dip wallet's PUBLIC address: its SOL balance goes on the page (read every 60 s)")
    ap.add_argument("--rpc", default=os.environ.get("DIPSHIP_RPC", "https://api.mainnet-beta.solana.com"),
                    help="RPC for the balance read (public by default; never put a keyed URL on the command line)")
    a = ap.parse_args()
    tok = token()
    if not tok:
        sys.exit("FAIL: no token (set DIPSHIP_TOKEN or write it to ~/.dipship_token)")
    lock = open("/tmp/dipship.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("FAIL: another dipship.py is running")
    try:
        os.nice(10)
    except OSError:
        pass
    sh = Shipper(a.url, tok, a.dir, backfill=a.backfill, wallet=a.wallet, rpc=a.rpc)
    print("dipship: %s -> %s (token %d chars)%s%s" % (a.dir, a.url, len(tok), " backfill" if a.backfill else "",
                                                     " wallet %s" % a.wallet if a.wallet else ""), flush=True)
    wait, last_err = POLL_S, 0.0
    while True:
        try:
            sent = sh.pass_once()
            if a.once and sh.wallet:
                print("wallet %s balance %s SOL" % (sh.wallet, "%.6f" % sh.bal[0] if sh.bal else "unread"), flush=True)
            if sent or a.once:
                print("%s sent %s" % (time.strftime("%H:%M:%S", time.gmtime()),
                                      ", ".join("%s %d B" % kv for kv in sent.items()) or "nothing new (ok)"),
                      flush=True)
            wait = POLL_S
        except Exception as e:  # noqa: BLE001 (network / server restart: retry with backoff)
            if a.once:
                sys.exit("FAIL: %s" % (e,))
            if time.time() - last_err > 60:
                print("%s error: %s (retrying)" % (time.strftime("%H:%M:%S", time.gmtime()), e), flush=True)
                last_err = time.time()
            wait = min(60.0, wait * 2)
        if a.once:
            return
        time.sleep(wait)


if __name__ == "__main__":
    main()
