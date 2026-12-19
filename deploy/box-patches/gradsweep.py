"""How many pump.fun curves sit inside grad_arm's WS watch window right now, and how many of them is grad_arm NOT
watching? (12-19, Jerome: DexScreener shows curves at 99% progress that are missing from our card.)

grad_arm only learns about a curve from a WS push, and Helius pushes an account only when it CHANGES. A curve that
sat untraded inside the window since grad_arm started never gets pushed, and grad_arm drops a curve after 30 min
with no update. This sweep reads every curve in the window once (getProgramAccounts, the same memcmp filters as the
WS subscription plus complete == 0, getProgramAccountsV2 pages, 107-byte dataSlice), applies grad_arm's seed filters (quote SOL, 60..200 SOL at completion), then splits them by SOL left and by whether they are in grad-watched.txt. READ-ONLY, one paged scan.

    cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; ~/sv/bin/python -u gradsweep.py

Key from env HELIUS_API_KEY (else HELIUS_MAIN_KEY), never printed.
"""
import base64
import collections
import json
import os
import sys
import time
import urllib.request

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
DISC = bytes([23, 183, 248, 55, 96, 216, 172, 96])
NEAR_BYTE29 = int(os.environ.get("GRAD_NEAR_BYTE29", "24"))
FEE = 0.0125
MIN_SOL = float(os.environ.get("GRAD_MIN_CURVE_SOL", "60"))
MAX_SOL = float(os.environ.get("GRAD_SWEEP_MAX_CURVE_SOL", "200"))
# WSOL mint So11111111111111111111111111111111111111112 as raw bytes
WSOL = bytes.fromhex("069b8857feab8184fb687f634618c035dac439dc1aeb3b5598a0f00000000001")
MAX_PAGES = int(os.environ.get("SWEEP_MAX_PAGES", "20000"))
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58(b):
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out
HERE = os.path.dirname(os.path.abspath(__file__))


def rpc(url, method, params):
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def sol_left(vt, vq, rt):
    if rt <= 0 or vt <= rt:
        return 0.0
    return vq * rt / (vt - rt) * (1 + FEE) / 1e9


def main():
    key = os.environ.get("HELIUS_API_KEY") or os.environ.get("HELIUS_MAIN_KEY")
    if not key:
        sys.exit("no HELIUS_API_KEY / HELIUS_MAIN_KEY in env (run: set -a; . ~/.shredenv; set +a)")
    url = "https://mainnet.helius-rpc.com/?api-key=" + key
    try:
        watched = set(open(os.path.join(HERE, "grad-watched.txt")).read().split())
    except OSError:
        watched = set()
    rows, calls, scanned, outside = [], 0, 0, 0
    # 12-19 ~13:20: ONE scan of open curves with real_token < 2^48 raw (bytes 30-31 zero, complete byte 48 zero),
    # byte29 < NEAR_BYTE29 kept locally. The first version ran 24 scans capped at 50 pages: Helius pages over its
    # index and returns few or no accounts per page until paginationKey is null, so every scan hit the cap.
    filt = [{"memcmp": {"offset": 0, "bytes": b58(DISC)}},
            {"memcmp": {"offset": 30, "bytes": b58(bytes([0, 0]))}},
            {"memcmp": {"offset": 48, "bytes": b58(bytes([0]))}}]
    key_, t0 = None, time.time()
    while True:
        cfg = {"encoding": "base64", "filters": filt, "dataSlice": {"offset": 8, "length": 107}, "limit": 10000}
        if key_:
            cfg["paginationKey"] = key_
        r = rpc(url, "getProgramAccountsV2", [PUMP, cfg])
        calls += 1
        if "error" in r:
            sys.exit("rpc error at page %d: %s" % (calls, r["error"]))
        res = r.get("result") or {}
        for a in res.get("accounts") or []:
            raw = base64.b64decode(a["account"]["data"][0])
            scanned += 1
            u = lambda o: int.from_bytes(raw[o:o + 8], "little")  # noqa: E731
            vt, vq, rt, rq, done = u(0), u(8), u(16), u(24), bool(raw[40])
            if raw[21] >= NEAR_BYTE29:      # byte 29 of the account
                outside += 1
                continue
            q = raw[75:107] if len(raw) >= 107 else b""
            quote_sol = (not q) or (not any(q)) or q == WSOL
            rows.append((a["pubkey"], vt, vq, rt, rq, done, quote_sol))
        key_ = res.get("paginationKey")
        if calls % 100 == 0:
            print("  page %d: open curves read %d, in window %d, %.0f s" % (calls, scanned, len(rows), time.time() - t0),
                  flush=True)
        if not key_ or calls >= MAX_PAGES:
            break
    print("scan %s: %d pages, %.0f s | open curves read %d (real_token < 2^48 raw) | in window %d | outside %d" % (
        "COMPLETE" if not key_ else "CUT at SWEEP_MAX_PAGES", calls, time.time() - t0, scanned, len(rows), outside))
    print("calls %d" % calls)
    open_all = [r for r in rows if not r[5] and r[3] > 0]
    cls = collections.Counter()
    open_ = []
    for r in open_all:
        tot = r[4] / 1e9 + sol_left(r[1], r[2], r[3])
        k = ("quote not SOL" if not r[6] else "small (< %g SOL at completion)" % MIN_SOL if tot < MIN_SOL
             else "non-standard (> %g SOL at completion)" % MAX_SOL if tot > MAX_SOL else None)
        if k:
            cls[k] += 1
        else:
            open_.append(r[:6])
    print("\ncurves matching the WS filter: %d (complete %d, empty %d, open %d)" % (
        len(rows), sum(r[5] for r in rows), sum(1 for r in rows if not r[5] and r[3] == 0), len(open_all)))
    print("grad_arm skips (same as the sweep's seed filters): %s" % (
        ", ".join("%s %d" % kv for kv in sorted(cls.items())) or "none"))
    print("TRADEABLE (SOL quote, %g..%g SOL at completion): %d" % (MIN_SOL, MAX_SOL, len(open_)))
    b = collections.Counter()
    bw = collections.Counter()
    for c, vt, vq, rt, rq, _ in open_:
        s = sol_left(vt, vq, rt)
        k = "<=1.5" if s <= 1.5 else "<=3" if s <= 3 else "<=8" if s <= 8 else ">8"
        b[k] += 1
        bw[k] += c in watched
    print("tradeable curves by SOL left (in grad-watched.txt / total):")
    for k in ("<=1.5", "<=3", "<=8", ">8"):
        print("  %-6s %d / %d" % (k, bw[k], b[k]))
    print("grad-watched.txt lists %d curves; %d of them are not in this sweep (left the window or completed)" % (
        len(watched), len(watched - {r[0] for r in rows})))
    print("\n10 tradeable curves closest to completion (curve, SOL left, real SOL, watched):")
    for c, vt, vq, rt, rq, _ in sorted(open_, key=lambda r: sol_left(r[1], r[2], r[3]))[:10]:
        print("  %s %7.3f %7.2f %s" % (c, sol_left(vt, vq, rt), rq / 1e9, "yes" if c in watched else "no"))


if __name__ == "__main__":
    main()
