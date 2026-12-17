"""Curve-completion watch (12-17, Jerome: 'look for pools a step away from migration ... we can do both').
MEASURE ONLY, never trades. Box-flat beside creation_probe.py / grad_crank.py.

Feeds the two crank modes of grad_crank.py:
  * complete mode: a curve is one buy away from completing -> we do the completing buy + MigrateV2 + pool buy in
    one tx (complete_crank_buy_ixs). Needs: how many curves/day sit within X SOL of completion, for how long, and
    how the last step happens (one big buy vs many small ones).
  * race mode: a curve just completed -> crank MigrateV2 + buy (crank_buy_ixs). Needs: when `complete` flips.

How: one Helius websocket programSubscribe on the pump program, filtered on the chain side to BondingCurve accounts
(discriminator at offset 0) whose real_token_reserves (u64 at 24) has its top bytes zero, i.e. fewer than
NEAR_BYTE29 x 2^40 raw tokens (~1.1M tokens each, ~0.45 SOL at the end-of-curve price) left. One subscription per
allowed value of byte 29 (0..NEAR_BYTE29-1) with bytes 30-31 zero. Every update of such a curve is pushed at
`processed` with its full data, so remaining SOL, the complete flag and the step size come straight from the account.
It runs as its own process with its own websocket (no runner restart; the shred proxy is untouched).

    python grad_curve.py run [--out grad-curves.jsonl] [--near-byte29 4]   log every update (append, resumable)
    python grad_curve.py summary [grad-curves.jsonl] [--near-sol 0.5,1,2]  per-curve stats

Rows: {"t", "slot", "curve", "rt", "rq", "vt", "vq", "complete", "rem_sol" (SOL to buy the rest, fee incl.),
"step_sol" (SOL value of the drop since the curve's previous row), "mint" (filled once per curve, async)}.
The WS URL comes from the env (WS_ENDPOINT / HELIUS_WS_URL, else HELIUS_API_KEY); never on the command line.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    import creation_probe as cp  # type: ignore
    import grad_crank as gc  # type: ignore
except ImportError:  # pragma: no cover
    from tradingbot import creation_probe as cp  # type: ignore
    from tradingbot import grad_crank as gc  # type: ignore

CURVE_DISC = bytes([23, 183, 248, 55, 96, 216, 172, 96])  # pump IDL account BondingCurve
NEAR_BYTE29 = 4


def subscribe_frames(near_byte29=NEAR_BYTE29, commitment="processed"):
    """programSubscribe frames: BondingCurve with real_token < near_byte29 x 2^40 raw."""
    disc = cp.b58encode(CURVE_DISC)
    out = []
    for i in range(int(near_byte29)):
        top = cp.b58encode(bytes([i, 0, 0]))
        out.append({"jsonrpc": "2.0", "id": 100 + i, "method": "programSubscribe",
                    "params": [gc.PUMP, {"encoding": "base64", "commitment": commitment,
                                         "filters": [{"memcmp": {"offset": 0, "bytes": disc}},
                                                     {"memcmp": {"offset": 29, "bytes": top}}]}]})
    return out


def parse_push(msg: dict):
    """programNotification -> (slot, curve address, raw bytes) or None."""
    if msg.get("method") != "programNotification":
        return None
    res = (msg.get("params") or {}).get("result") or {}
    val = res.get("value") or {}
    acc = val.get("account") or {}
    data = acc.get("data")
    if not val.get("pubkey") or not data:
        return None
    raw = base64.b64decode(data[0] if isinstance(data, list) else data)
    return (res.get("context") or {}).get("slot"), val["pubkey"], raw


class CurveLog:
    """Per-curve state + row building (pure; I/O stays in run())."""

    def __init__(self, write, clock=time.time):
        self.write, self.clock = write, clock
        self.last: dict[str, dict] = {}
        self.mint: dict[str, str] = {}

    def on_push(self, slot, curve, raw):
        c = gc.parse_curve(raw)
        if not c or raw[:8] != CURVE_DISC:
            return None
        prev = self.last.get(curve)
        rem = gc.complete_cost(c)
        row = {"t": round(self.clock(), 3), "slot": slot, "curve": curve, "rt": c["real_token"],
               "rq": c["real_quote"], "vt": c["virtual_token"], "vq": c["virtual_quote"],
               "complete": c["complete"], "rem_sol": round(rem["with_fee"] / 1e9, 6)}
        if prev is not None and prev["rt"] > c["real_token"] and prev["vt"] > 0:
            if c["virtual_quote"] > prev["vq"]:   # SOL the curve took in since the last row
                row["step_sol"] = round((c["virtual_quote"] - prev["vq"]) / 1e9, 6)
            else:                                   # quote side not moved (e.g. migration): value tokens at prev price
                row["step_sol"] = round((prev["rt"] - c["real_token"]) * prev["vq"] / prev["vt"] / 1e9, 6)
        if prev is not None and (prev["rt"], prev["rq"], prev["complete"]) == (row["rt"], row["rq"], row["complete"]):
            return None  # nothing changed (re-push)
        if curve in self.mint:
            row["mint"] = self.mint[curve]
        self.last[curve] = row
        self.write(row)
        return row


def _mint_of(rpc, curve):
    """The curve's token account -> its mint (Token and Token-2022)."""
    for prog in (gc.TOKEN, gc.TOKEN_2022):
        r = rpc("getTokenAccountsByOwner", [curve, {"programId": prog}, {"encoding": "jsonParsed"}]) or {}
        for v in r.get("value") or []:
            m = (((v.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info", {}).get("mint")
            if m:
                return m
    return None


def run(out, near_byte29=NEAR_BYTE29, stop=None, log=print):  # pragma: no cover - box I/O
    import dip_feed  # type: ignore
    url = dip_feed.ws_url_from_env()
    key = os.environ.get("HELIUS_API_KEY")
    rpc_url = "https://mainnet.helius-rpc.com/?api-key=" + key if key else None
    http = cp.Http()

    def rpc(method, params):
        r = http.post(rpc_url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        return r.get("result")

    lock = threading.Lock()

    def write(row):
        with lock, open(out, "a") as fh:
            fh.write(json.dumps(row) + "\n")

    cl = CurveLog(write)
    pending: set[str] = set()

    def look_mint(curve):
        try:
            m = _mint_of(rpc, curve)
            if m:
                cl.mint[curve] = m
                write({"t": round(time.time(), 3), "curve": curve, "mint": m, "kind": "mint"})
        except Exception as e:
            log("[gcurve] mint lookup %s: %r" % (curve[:8], e))

    n, t_sum = 0, time.time()
    while not (stop and stop.is_set()):
        try:
            ws = dip_feed.ws_connect(url)
            for f in subscribe_frames(near_byte29):
                ws.send(json.dumps(f))
            log("[gcurve] subscribed %d filters (real_token < %d x 2^40 raw)" % (near_byte29, near_byte29))
            while not (stop and stop.is_set()):
                txt = ws.recv(5.0)
                if txt is None:
                    continue
                msg = json.loads(txt)
                if "error" in msg:
                    log("[gcurve] ws error %s" % msg["error"])
                p = parse_push(msg)
                if not p:
                    continue
                row = cl.on_push(*p)
                if row:
                    n += 1
                    if rpc_url and row["curve"] not in cl.mint and row["curve"] not in pending:
                        pending.add(row["curve"])
                        threading.Thread(target=look_mint, args=(row["curve"],), daemon=True).start()
                if time.time() - t_sum >= 60:
                    near = sum(1 for r in cl.last.values() if not r["complete"])
                    log("[gcurve] %s rows %d | curves seen %d, near now %d, completed %d" % (
                        time.strftime("%H:%M:%S", time.gmtime()), n, len(cl.last), near,
                        sum(1 for r in cl.last.values() if r["complete"])))
                    t_sum = time.time()
        except Exception as e:
            log("[gcurve] ws dropped: %r; reconnect in 3 s" % (e,))
            time.sleep(3)


def summarize(path, near_sols=(0.5, 1.0, 2.0), out=print):
    curves: dict[str, list] = {}
    mints = {}
    for line in open(path):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("kind") == "mint":
            mints[r["curve"]] = r["mint"]
            continue
        curves.setdefault(r["curve"], []).append(r)
    if not curves:
        out("no rows")
        return
    t0 = min(rs[0]["t"] for rs in curves.values())
    t1 = max(rs[-1]["t"] for rs in curves.values())
    days = max((t1 - t0) / 86400, 1e-9)
    done = {c: rs for c, rs in curves.items() if any(r["complete"] for r in rs)}
    out("rows %d, curves %d over %.2f h; completed while watched %d (%.0f/day)" % (
        sum(len(v) for v in curves.values()), len(curves), (t1 - t0) / 3600, len(done), len(done) / days))
    # the step that completed the curve, and the remaining SOL just before it
    last_steps, before = [], []
    for c, rs in done.items():
        i = next(k for k, r in enumerate(rs) if r["complete"])
        if i > 0:
            before.append(rs[i - 1]["rem_sol"])
            last_steps.append(rs[i].get("step_sol") or rs[i - 1]["rem_sol"])

    def q(xs, p):
        xs = sorted(xs)
        return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else float("nan")
    if before:
        out("remaining SOL on the row before completion: median %.3f p25 %.3f p75 %.3f (n %d)" % (
            q(before, .5), q(before, .25), q(before, .75), len(before)))
        out("completing step SOL: median %.3f p75 %.3f p90 %.3f" % (q(last_steps, .5), q(last_steps, .75),
                                                                    q(last_steps, .9)))
    for x in near_sols:
        waits, hit = [], 0
        for c, rs in done.items():
            first = next((r for r in rs if not r["complete"] and r["rem_sol"] <= x), None)
            comp = next(r for r in rs if r["complete"])
            if first:
                hit += 1
                waits.append((comp["slot"] or 0) - (first["slot"] or 0))
        out("completed curves first seen within %.2f SOL of completing: %d of %d; slots from there to completion "
            "median %s p25 %s p75 %s" % (x, hit, len(done), q(waits, .5), q(waits, .25), q(waits, .75)))
    stuck = [c for c, rs in curves.items() if c not in done]
    out("near but not completed (yet): %d curves; their last remaining SOL median %.3f" % (
        len(stuck), q([curves[c][-1]["rem_sol"] for c in stuck], .5)))


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    if not a:
        print(__doc__)
        return 0

    def opt(name, default):
        return a[a.index(name) + 1] if name in a and a.index(name) + 1 < len(a) else default
    if a[0] == "run":
        run(opt("--out", os.path.join(HERE, "grad-curves.jsonl")), int(opt("--near-byte29", NEAR_BYTE29)))
        return 0
    if a[0] == "summary":
        path = a[1] if len(a) > 1 and not a[1].startswith("--") else os.path.join(HERE, "grad-curves.jsonl")
        summarize(path, tuple(float(x) for x in opt("--near-sol", "0.5,1,2").split(",")))
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
