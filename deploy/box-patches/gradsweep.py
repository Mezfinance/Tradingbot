"""How many pump.fun curves sit inside grad_arm's WS watch window right now, and how many of them is grad_arm NOT
watching? (12-19, Jerome: DexScreener shows curves at 99% progress that are missing from our card.)

grad_arm only learns about a curve from a WS push, and Helius pushes an account only when it CHANGES. A curve that
sat untraded inside the window since grad_arm started never gets pushed, and grad_arm drops a curve after 30 min
with no update. This sweep reads every curve in the window once (getProgramAccounts, the same memcmp filters as the
WS subscription, 41-byte dataSlice), then splits them by SOL left and by whether they are in grad-watched.txt. READ-ONLY, GRAD_NEAR_BYTE29 calls (24 by default).

    cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; ~/sv/bin/python -u gradsweep.py

Key from env HELIUS_API_KEY (else HELIUS_MAIN_KEY), never printed.
"""
import base64
import collections
import json
import os
import sys
import urllib.request

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
DISC = bytes([23, 183, 248, 55, 96, 216, 172, 96])
NEAR_BYTE29 = int(os.environ.get("GRAD_NEAR_BYTE29", "24"))
FEE = 0.0125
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
    rows = []
    for i in range(NEAR_BYTE29):
        filt = [{"memcmp": {"offset": 0, "bytes": base64.b64encode(DISC).decode(), "encoding": "base64"}},
                {"memcmp": {"offset": 29, "bytes": base64.b64encode(bytes([i, 0, 0])).decode(), "encoding": "base64"}}]
        r = rpc(url, "getProgramAccounts", [PUMP, {"encoding": "base64", "filters": filt,
                                                    "dataSlice": {"offset": 8, "length": 41}}])
        if "error" in r:
            sys.exit("rpc error at byte29=%d: %s" % (i, r["error"]))
        for a in r.get("result") or []:
            raw = base64.b64decode(a["account"]["data"][0])
            u = lambda o: int.from_bytes(raw[o:o + 8], "little")  # noqa: E731
            vt, vq, rt, rq, done = u(0), u(8), u(16), u(24), bool(raw[40])
            rows.append((a["pubkey"], vt, vq, rt, rq, done))
        print("byte29 %2d: %d curves so far" % (i, len(rows)), flush=True)
    open_ = [r for r in rows if not r[5] and r[3] > 0]
    print("\ncurves matching the WS filter: %d (complete %d, empty %d, open %d)" % (
        len(rows), sum(r[5] for r in rows), sum(1 for r in rows if not r[5] and r[3] == 0), len(open_)))
    b = collections.Counter()
    bw = collections.Counter()
    for c, vt, vq, rt, rq, _ in open_:
        s = sol_left(vt, vq, rt)
        k = "<=1.5" if s <= 1.5 else "<=3" if s <= 3 else "<=8" if s <= 8 else ">8"
        b[k] += 1
        bw[k] += c in watched
    print("open curves by SOL left (in grad-watched.txt / total):")
    for k in ("<=1.5", "<=3", "<=8", ">8"):
        print("  %-6s %d / %d" % (k, bw[k], b[k]))
    print("grad-watched.txt lists %d curves; %d of them are not in this sweep (left the window or completed)" % (
        len(watched), len(watched - {r[0] for r in rows})))
    print("\n10 open curves closest to completion (curve, SOL left, real SOL, watched):")
    for c, vt, vq, rt, rq, _ in sorted(open_, key=lambda r: sol_left(r[1], r[2], r[3]))[:10]:
        print("  %s %7.3f %7.2f %s" % (c, sol_left(vt, vq, rt), rq / 1e9, "yes" if c in watched else "no"))


if __name__ == "__main__":
    main()
