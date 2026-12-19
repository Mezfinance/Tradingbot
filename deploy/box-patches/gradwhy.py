"""Why isn't this coin on the Grad sniper live card? (12-19, Jerome: BAWK close to graduation on dexscreener but not
on our card). READ-ONLY: one getAccountInfo on the pump.fun bonding curve of MINT, then the same checks grad_arm.py
(watch window) and gradlive.py (card filters) apply, plus whether MINT is in grad-watched.txt and the processes run.

    cd /root/ls/prev2 && set -a; . ~/.shredenv; set +a; ~/sv/bin/python -u gradwhy.py MINT

Key from env HELIUS_API_KEY (else HELIUS_MAIN_KEY), never printed.
"""
import base64
import json
import os
import sys
import urllib.request

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
WSOL = "So11111111111111111111111111111111111111112"
NEAR_BYTE29 = int(os.environ.get("GRAD_NEAR_BYTE29", "24"))     # grad_arm WS filter: byte 29 of the curve < this
MIN_CURVE_SOL = float(os.environ.get("GRAD_MIN_CURVE_SOL", "60"))
MAX_SANE_SOL = 200.0
FEE = 0.0125
HERE = os.path.dirname(os.path.abspath(__file__))


def rpc(url, method, params):
    req = urllib.request.Request(url, json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def running(name):
    hits = []
    for p in os.listdir("/proc"):
        if p.isdigit():
            try:
                cmd = open("/proc/%s/cmdline" % p, "rb").read().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            if name in cmd and "gradwhy" not in cmd:
                hits.append(p)
    return hits


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    mint = sys.argv[1].strip()
    k = os.environ.get("HELIUS_API_KEY") or os.environ.get("HELIUS_MAIN_KEY")
    if not k:
        print("FAIL: no HELIUS_API_KEY / HELIUS_MAIN_KEY in env (set -a; . ~/.shredenv; set +a)")
        return 1
    url = "https://mainnet.helius-rpc.com/?api-key=" + k
    from solders.pubkey import Pubkey
    curve = str(Pubkey.find_program_address([b"bonding-curve", bytes(Pubkey.from_string(mint))],
                                            Pubkey.from_string(PUMP))[0])
    print("mint   ", mint, "(ends in 'pump')" if mint.endswith("pump") else "(does NOT end in 'pump')")
    print("curve  ", curve)
    v = (rpc(url, "getAccountInfo", [curve, {"encoding": "base64", "commitment": "confirmed"}]).get("result") or {}).get("value")
    if not v:
        print("VERDICT: no pump.fun bonding curve for this mint -> other launchpad; the sniper only watches pump.fun curves")
        return 0
    if v.get("owner") != PUMP:
        print("VERDICT: curve account owner %s is not pump.fun" % v.get("owner"))
        return 0
    raw = base64.b64decode(v["data"][0])
    u = lambda o: int.from_bytes(raw[o:o + 8], "little")  # noqa: E731
    vt, vq, rt, rq, complete = u(8), u(16), u(24), u(32), bool(raw[48])
    quote = WSOL
    if len(raw) >= 115 and any(raw[83:115]):
        quote = str(Pubkey.from_bytes(raw[83:115]))
    left = (vq * rt / (vt - rt) / 1e9 * (1 + FEE)) if vt > rt else 0.0
    at_done = rq / 1e9 + left
    b29 = raw[29]
    tsup = u(40)
    px = (vq / 1e9) / (vt / 1e6) if vt else 0.0
    print("raw: len %d | virtual_token %d | virtual_quote %d | real_token %d | real_quote %d | total_supply %d | bytes29-31 %s | mayhem %s cashback %s"
          % (len(raw), vt, vq, rt, rq, tsup, list(raw[29:32]), raw[81] if len(raw) > 81 else None, raw[82] if len(raw) > 82 else None))
    print("price %.3e SOL/token | mcap %.1f SOL (total supply %.0fM) | SOL needed by constant product %.3f (no fee) | virtual minus real tokens %.2fM"
          % (px, px * tsup / 1e6, tsup / 1e12, (vq * rt / (vt - rt) / 1e9) if vt > rt else -1, (vt - rt) / 1e12))
    print("complete %s | real SOL in %.2f | tokens left %.2fM | SOL to complete ~%.2f | SOL at completion ~%.1f | quote %s"
          % (complete, rq / 1e9, rt / 1e12, left, at_done, "SOL" if quote == WSOL else quote))
    print("watch window: byte29 %d vs < %d (~10.8 SOL from completion) -> %s"
          % (b29, NEAR_BYTE29, "INSIDE" if b29 < NEAR_BYTE29 else "OUTSIDE (too far from completion)"))
    why = []
    if complete:
        why.append("curve already complete (graduated / migrating)")
    if b29 >= NEAR_BYTE29:
        why.append("too far from completion: ~%.1f SOL left, the sniper watches <= ~10.8" % left)
    if quote != WSOL:
        why.append("quote is not SOL (card hides it)")
    if at_done > MAX_SANE_SOL:
        why.append("> %.0f SOL at completion = non-standard (card hides it)" % MAX_SANE_SOL)
    if at_done < MIN_CURVE_SOL:
        why.append("< %.0f SOL at completion (GRAD_MIN_CURVE_SOL, sniper skips, card hides)" % MIN_CURVE_SOL)
    wf = os.path.join(HERE, "grad-watched.txt")
    try:
        txt = open(wf).read()
        age = __import__("time").time() - os.path.getmtime(wf)
        print("grad-watched.txt: %d curves, written %.0f s ago, this curve %s"
              % (len([x for x in txt.split() if x]), age, "LISTED" if curve in txt or mint in txt else "not listed"))
        if age > 10:
            why.append("grad-watched.txt is %.0f s old: grad_arm not writing it" % age)
    except OSError:
        print("grad-watched.txt: missing")
        why.append("no grad-watched.txt (grad_arm not running here)")
    for name in ("grad_arm.py", "gradlive.py"):
        p = running(name)
        print("%-12s %s" % (name, ("running pid " + ",".join(p)) if p else "NOT running"))
        if not p:
            why.append("%s not running" % name)
    print("VERDICT:", "; ".join(why) if why else "should be on the card (check the card's hidden count / supermeme deploy)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
