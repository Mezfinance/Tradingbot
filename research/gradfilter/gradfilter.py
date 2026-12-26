#!/usr/bin/env python3
"""12-19 Jerome: 'let's get onto a pumps v fades filter for graduations'.

Which pump.fun graduations pump after the migration and which fade, judged ONLY on what is known when the ride
sniper buys (the curve has <= --cap SOL left), and priced as the ride trade: buy the last S SOL of the curve,
a bot migrates, sell at +hold s after the migration or at the first read 20% under cost (SL).

Stdlib only, read-only (Helius getTransactionsForAddress / getAccountInfo on the MAIN key from env:
HELIUS_API_KEY, else HELIUS_MAIN_KEY, else the api-key in RPC). Checkpoints every page / pool; a rerun resumes.

    python3 -u gradfilter.py events --dir D --days 10          every successful pump.fun migrate_v2 (chain, unbiased)
    python3 -u gradfilter.py fetch  --dir D --max-credits 300000 [--probe 20]
                                                                per real migration (seed 50-100 SOL): curve history
                                                                to the migration + pool reads to +3600 s (19 marks)
    python3 -u gradfilter.py report --dir D [--hold 60] [--sl 20] [--size 1] [--cap 1] > report.txt
    python3 -u gradfilter.py windows --dir D [--windows 1,2,3,5,10] [--rts 0.30]
                                                                bigger entry windows: reach + ride P&L, complete vs
                                                                early entry, round_trip_share split
    python3 -u gradfilter.py sizing --dir D [--grid 0.5:10:0.5] [--rts 0.30]
                                                                how much SOL to load: COMPLETE ride per cap, SOL/day,
                                                                halves, marginal SOL/day, regression of % on size

Universe = the pump withdraw authority's successful txs that carry a migrate_v2 (top level or CPI): every
migration, not the watcher's GeckoTerminal survivors. Pools are fetched in a fixed pseudo-random order, so a
partial fetch is a fair sample.

Pricing: bag = tokens for the last S SOL of a standard curve (gradcomplete.curve_tokens); value at a read =
constant product into the pool's vault reserves + the pool's boost (virtual quote @245, read on chain; else
85 - opening vault SOL), pool fee --fee-bps, capped at vault SOL; net = value - S - --fixed (tips + tx fees).
Reads: the pool's first 100 txs (fine path for the first seconds) + one point read per mark (newest pool tx at or
before mig + m s). SL is checked on those reads only (blockTime is 1 s), so a fast crash between reads is missed
and the SL exit price is the read's, not a worse fill. The historic path contains whatever the real completer
did, incl. a big buy bundled with the migration (rarely there when WE complete: bundlefix 95/98); every table is
also split by that class.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import re
import statistics
import sys
import time
import urllib.request

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_GLOBAL = "4wTV1YmiEkRvAtNtsSGPtUrqRYQMe5SKy2uB4Jjaxnjf"
WSOL = "So11111111111111111111111111111111111111112"
MIGRATE_V2 = bytes.fromhex("bbcb121fceedfe29")
# MigrateV2 account order (tradingbot/grad_crank.NAMES)
I_MINT, I_QUOTE, I_CURVE, I_POOL = 2, 3, 4, 10
B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

VT0, VQ0, RT0 = 1_073_000_000.0, 30.0, 793_100_000.0
VT_END = VT0 - RT0
K = VT0 * VQ0
VQ_END = K / VT_END                     # ~115.0 virtual SOL at completion
REAL_END = VQ_END - VQ0                 # ~85.0 real SOL
ATA_TO_VT = VT_END - (1_000_000_000.0 - RT0)   # curve token account + this = virtual tokens (~73.0M)
MARKS = (5, 10, 15, 20, 30, 45, 60, 90, 120, 180, 240, 300, 420, 600, 900, 1200, 1800, 2700, 3600)
SUPPLY = 1_000_000_000.0


# -- helpers -------------------------------------------------------------------------------------------------------
def b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + B58.index(ch)
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + body


def b58encode(raw: bytes) -> str:
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\0"))) + out


def api_key() -> str:
    k = os.environ.get("HELIUS_API_KEY") or os.environ.get("HELIUS_MAIN_KEY") or ""
    if not k:
        m = re.search(r"api-key=([0-9a-fA-F-]{20,})", os.environ.get("RPC", "") + " " + os.environ.get("RPC_URL", ""))
        k = m.group(1) if m else ""
    if not k:
        raise SystemExit("no Helius key: set HELIUS_API_KEY (main key), or source ~/.shredenv on the box")
    return k


def save_atomic(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def read_jsonl(path: str):
    if not os.path.exists(path):
        return
    with open(path) as fh:
        for line in fh:
            try:
                yield json.loads(line)
            except ValueError:
                pass


class RPC:
    def __init__(self, rps: float = 8.0, credits_cap: int = 10 ** 9):
        self.url = "https://mainnet.helius-rpc.com/?api-key=" + api_key()
        self.gap = 1.0 / max(rps, 0.1)
        self.last = 0.0
        self.credits = 0
        self.cap = credits_cap
        self.calls = 0

    def call(self, method: str, params: list, credits: int = 10):
        if self.credits + credits > self.cap:
            raise CapReached()
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        wait = 2.0
        for attempt in range(8):
            d = self.last + self.gap - time.time()
            if d > 0:
                time.sleep(d)
            self.last = time.time()
            self.calls += 1
            try:
                req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    out = json.loads(r.read())
            except Exception as exc:  # noqa: BLE001
                msg = str(exc).replace(self.url, "<rpc>")
                print("  WARN %s attempt %d: %s" % (method, attempt + 1, msg[:160]), file=sys.stderr, flush=True)
                time.sleep(wait)
                wait = min(wait * 2, 60)
                continue
            self.credits += credits
            if out.get("error"):
                print("  WARN %s error: %s" % (method, str(out["error"])[:200]), file=sys.stderr, flush=True)
                if attempt < 2:
                    time.sleep(wait)
                    continue
                return None
            return out.get("result")
        return None

    def gtfa(self, address: str, opts: dict):
        o = {"transactionDetails": "full", "limit": 100, "encoding": "jsonParsed",
             "maxSupportedTransactionVersion": 1}
        o.update(opts)
        return self.call("getTransactionsForAddress", [address, o], 10)

    def accounts(self, addrs: list):
        res = self.call("getMultipleAccounts", [addrs, {"encoding": "base64", "commitment": "confirmed"}], 1)
        out = {}
        for a, v in zip(addrs, (res or {}).get("value") or [None] * len(addrs)):
            out[a] = base64.b64decode(v["data"][0]) if v and v.get("data") else None
        return out


class CapReached(Exception):
    pass


def keys_of(tx: dict) -> list:
    msg = ((tx.get("transaction") or {}).get("message") or {})
    return [a.get("pubkey") if isinstance(a, dict) else a for a in msg.get("accountKeys") or []]


def tok_amount(b: dict) -> float:
    u = b.get("uiTokenAmount") or {}
    try:
        return int(u.get("amount") or 0) / 10 ** int(u.get("decimals") or 0)
    except (TypeError, ValueError):
        return float(u.get("uiAmount") or 0.0)


def balances(tx: dict, side: str) -> dict:
    """(owner, mint) -> amount from pre/postTokenBalances."""
    out = {}
    for b in (tx.get("meta") or {}).get(side) or []:
        k = (b.get("owner"), b.get("mint"))
        out[k] = out.get(k, 0.0) + tok_amount(b)
    return out


def find_migrate(tx: dict) -> list | None:
    """Account list of a pump migrate_v2 (top level or inner) in a jsonParsed tx."""
    msg = ((tx.get("transaction") or {}).get("message") or {})
    ixs = list(msg.get("instructions") or [])
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        ixs += inner.get("instructions") or []
    for ix in ixs:
        if ix.get("programId") != PUMP or "data" not in ix:
            continue
        try:
            if b58decode(ix["data"])[:8] == MIGRATE_V2:
                return list(ix.get("accounts") or [])
        except ValueError:
            continue
    return None


def pool_state(tx: dict, pool: str, mint: str, side: str = "postTokenBalances"):
    bal = balances(tx, side)
    b, q = bal.get((pool, mint)), bal.get((pool, WSOL))
    return (q, b) if b and q else None


# -- events --------------------------------------------------------------------------------------------------------
def withdraw_authority(rpc: RPC) -> str:
    raw = rpc.accounts([PUMP_GLOBAL]).get(PUMP_GLOBAL)
    if not raw or len(raw) < 145:
        raise SystemExit("pump Global account unreadable")
    return b58encode(raw[113:145])


def migration_row(tx: dict) -> dict | None:
    if (tx.get("meta") or {}).get("err") is not None:
        return None
    acc = find_migrate(tx)
    if not acc or len(acc) <= I_POOL:
        return None
    mint, quote, curve, pool = acc[I_MINT], acc[I_QUOTE], acc[I_CURVE], acc[I_POOL]
    st = pool_state(tx, pool, mint)
    sig = ((tx.get("transaction") or {}).get("signatures") or [None])[0]
    return {"sig": sig, "slot": tx.get("slot"), "bt": tx.get("blockTime"), "mint": mint, "quote": quote,
            "curve": curve, "pool": pool, "cranker": (keys_of(tx) or [None])[0],
            "seed_sol": st[0] if st else None, "seed_tok": st[1] if st else None}


def cmd_events(a) -> None:
    os.makedirs(a.dir, exist_ok=True)
    rpc = RPC(a.rps, a.max_credits)
    auth = a.authority or withdraw_authority(rpc)
    st_path, ev_path = os.path.join(a.dir, "events_state.json"), os.path.join(a.dir, "events.jsonl")
    st = json.load(open(st_path)) if os.path.exists(st_path) else {}
    if st.get("done"):
        print("events already complete (%s); delete %s to refetch" % (st.get("note"), st_path))
        return
    since = st.get("since") or int(time.time() - a.days * 86400)
    st.setdefault("since", since)
    st.setdefault("start", int(time.time()))
    seen = {r["sig"] for r in read_jsonl(ev_path)}
    print("withdraw authority %s; migrations back to %s UTC; %d already saved" % (
        auth, time.strftime("%m-%d %H:%M", time.gmtime(since)), len(seen)), flush=True)
    pages, n_new = 0, 0
    with open(ev_path, "a") as fh:
        while True:
            opts = {"sortOrder": "desc", "filters": {"status": "succeeded",
                                                      "blockTime": {"gte": since, "lte": st["start"]}}}
            if st.get("token"):
                opts["paginationToken"] = st["token"]
            try:
                res = rpc.gtfa(auth, opts)
            except CapReached:
                print("credit cap reached; rerun to continue", flush=True)
                break
            if res is None:
                print("call failed; rerun to continue", flush=True)
                break
            data = res.get("data") or []
            pages += 1
            for tx in data:
                r = migration_row(tx)
                if r and r["sig"] not in seen:
                    seen.add(r["sig"])
                    fh.write(json.dumps(r) + "\n")
                    n_new += 1
            fh.flush()
            st["token"] = res.get("paginationToken")
            oldest = min((t.get("blockTime") or 0 for t in data), default=0)
            st["oldest"] = oldest or st.get("oldest")
            if not data or not st["token"]:
                st["done"] = True
                st["note"] = "to %s" % time.strftime("%m-%d %H:%M", time.gmtime(st.get("oldest") or since))
            save_atomic(st_path, st)
            if pages % 10 == 0 or st.get("done"):
                print("pages %d, migrations %d (+%d), oldest %s, credits %d" % (
                    pages, len(seen), n_new, time.strftime("%m-%d %H:%M", time.gmtime(st.get("oldest") or since)),
                    rpc.credits), flush=True)
            if st.get("done"):
                break
    real = [r for r in read_jsonl(ev_path) if is_real(r, a)]
    print("saved %d migrations, %d real (seed %g-%g SOL, %g-%g tokens, WSOL quote)" % (
        len(seen), len(real), a.seed_lo, a.seed_hi, a.tok_lo, a.tok_hi))


def is_real(r: dict, a) -> bool:
    return (r.get("quote") == WSOL and r.get("seed_sol") and r.get("seed_tok")
            and a.seed_lo <= r["seed_sol"] <= a.seed_hi and a.tok_lo <= r["seed_tok"] <= a.tok_hi)


# -- fetch ---------------------------------------------------------------------------------------------------------
def curve_trades(tx: dict, curve: str, mint: str):
    """One curve tx -> list of (trader, sol_in_to_curve, tokens_to_trader, curve_ata_after), one per wallet whose token
    balance moved, biggest first (12-23: the old curve_trade credited only the biggest wallet, so a launch tx where
    several wallets bought lost every buyer but one: live top10 read ~0.1-0.4 on curves whose real top10 was ~0.8).
    SOL is split by token share at the tx's net price (signed like the tokens: + = bought). Tokens the curve gave out
    that no wallet's token balance shows (sum of legs off by > 1% of the curve change) go to the fee payer, as before.
    [] when the tx is not a curve trade."""
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return []
    keys = keys_of(tx)
    sol = 0.0
    if curve in keys:
        i = keys.index(curve)
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        if i < len(pre) and i < len(post):
            sol += (post[i] - pre[i]) / 1e9
    pre, post = balances(tx, "preTokenBalances"), balances(tx, "postTokenBalances")
    sol += post.get((curve, WSOL), 0.0) - pre.get((curve, WSOL), 0.0)
    if find_migrate(tx):
        return []
    c0, c1 = pre.get((curve, mint)), post.get((curve, mint))
    if c1 is None:
        return []
    d_curve = c1 - (c0 if c0 is not None else SUPPLY)     # create+dev buy: the curve account starts with the supply
    if abs(d_curve) < 1e-6:
        return []
    legs = {}
    for (owner, m), v in post.items():
        if m != mint or owner == curve:
            continue
        d = v - pre.get((owner, m), 0.0)
        if abs(d) >= 1e-6:
            legs[owner] = legs.get(owner, 0.0) + d
    for (owner, m), v in pre.items():          # a seller whose token account closed
        if m == mint and owner != curve and (owner, m) not in post and v >= 1e-6:
            legs[owner] = legs.get(owner, 0.0) - v
    rest = -d_curve - sum(legs.values())
    if not legs or abs(rest) > 0.01 * abs(d_curve):
        who = (keys or [None])[0]
        legs[who] = legs.get(who, 0.0) + rest
    px = sol / -d_curve                                    # SOL into the curve per token out of it (> 0)
    out = [(w, round(px * t, 9), round(t, 3), round(c1, 3)) for w, t in legs.items() if abs(t) >= 1e-3]
    out.sort(key=lambda x: -abs(x[2]))
    return out


def curve_trade(tx: dict, curve: str, mint: str):
    """One curve tx -> (trader, sol_in_to_curve, tokens_to_trader, curve_ata_after) or None. ONE trader per tx (the biggest
    token move): same as the live sniper's grad_rts copy and every saved pools.jsonl (12-23 Jerome keeps it; the
    every-wallet count is curve_trades, only behind fetch --all-legs)."""
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return None
    keys = keys_of(tx)
    sol = 0.0
    if curve in keys:
        i = keys.index(curve)
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        if i < len(pre) and i < len(post):
            sol += (post[i] - pre[i]) / 1e9
    pre, post = balances(tx, "preTokenBalances"), balances(tx, "postTokenBalances")
    sol += post.get((curve, WSOL), 0.0) - pre.get((curve, WSOL), 0.0)
    if find_migrate(tx):
        return None
    c0, c1 = pre.get((curve, mint)), post.get((curve, mint))
    if c1 is None:
        return None
    d_curve = c1 - (c0 if c0 is not None else SUPPLY)     # create+dev buy: the curve account starts with the supply
    if abs(d_curve) < 1e-6:
        return None
    best, who = 0.0, None
    for (owner, m), v in post.items():
        if m != mint or owner == curve:
            continue
        d = v - pre.get((owner, m), 0.0)
        if d * d_curve < 0 and abs(d) > abs(best):
            best, who = d, owner
    for (owner, m), v in pre.items():          # a seller whose token account closed
        if m == mint and owner != curve and (owner, m) not in post and -v * d_curve < 0 and v > abs(best):
            best, who = -v, owner
    if who is None:
        who = (keys or [None])[0]
        best = -d_curve
    return who, round(sol, 9), round(best, 3), round(c1, 3)


def fetch_curve(rpc: RPC, curve: str, mint: str, mig_bt: int, max_pages: int, all_legs: bool = False):
    """Curve txs newest-first from the migration back to creation (or max_pages). Returns (rows asc, reached start,
    creator, created_bt, pages)."""
    rows, tok, pages, reached, first = [], None, 0, False, None
    while pages < max_pages:
        opts = {"sortOrder": "desc", "filters": {"blockTime": {"lte": int(mig_bt) + 1}, "status": "succeeded"}}
        if tok:
            opts["paginationToken"] = tok
        res = rpc.gtfa(curve, opts)
        if res is None:
            raise RuntimeError("curve history call failed")
        pages += 1
        data = res.get("data") or []
        for tx in data:
            first = tx
            legs = curve_trades(tx, curve, mint) if all_legs else [t for t in [curve_trade(tx, curve, mint)] if t]
            for t in legs:
                rows.append([tx.get("blockTime"), tx.get("slot")] + list(t))
        tok = res.get("paginationToken")
        if not data or not tok:
            reached = True
            break
    rows.reverse()
    creator = created = None
    if reached and first is not None:
        creator, created = (keys_of(first) or [None])[0], first.get("blockTime")
    return rows, reached, creator, created, pages


def pool_point(rpc: RPC, pool: str, mint: str, ts: int):
    res = rpc.gtfa(pool, {"sortOrder": "desc", "limit": 25, "filters": {"blockTime": {"lte": int(ts)},
                                                                         "status": "succeeded"}})
    for tx in (res or {}).get("data") or []:
        st = pool_state(tx, pool, mint)
        if st:
            return [tx.get("blockTime"), tx.get("slot"), round(st[0], 6), round(st[1], 3)]
    return None


def fetch_pool(rpc: RPC, ev: dict, a) -> dict:
    curve, mint, pool, bt = ev["curve"], ev["mint"], ev["pool"], int(ev["bt"])
    c0 = rpc.credits
    trades, reached, creator, created, pages = fetch_curve(rpc, curve, mint, bt, a.curve_pages,
                                                           bool(getattr(a, "all_legs", False)))
    wallets, widx, rows = [], {}, []
    for r in trades:
        w = r[2]
        if w not in widx:
            widx[w] = len(wallets)
            wallets.append(w)
        rows.append([r[0], r[1], widx[w], r[3], r[4], r[5]])
    # pool: first 100 txs (fine early path + migration-slot flow), then one point read per mark
    res = rpc.gtfa(pool, {"sortOrder": "asc", "filters": {"status": "succeeded"}})
    early = []
    for tx in (res or {}).get("data") or []:
        st = pool_state(tx, pool, mint)
        if not st:
            continue
        pre = pool_state(tx, pool, mint, "preTokenBalances")
        d_sol = st[0] - pre[0] if pre else None
        early.append([tx.get("blockTime"), tx.get("slot"), ((keys_of(tx) or [""])[0] or "")[:12],
                      round(d_sol, 6) if d_sol is not None else None, round(st[0], 6), round(st[1], 3)])
    marks = {}
    last_bt = early[-1][0] if early else bt
    for m in MARKS:
        if bt + m <= last_bt:          # covered by the first 100 txs: take the newest early row at or before it
            cand = [e for e in early if e[0] <= bt + m]
            if cand:
                e = cand[-1]
                marks[str(m)] = [e[0], e[1], e[4], e[5]]
                continue
        marks[str(m)] = pool_point(rpc, pool, mint, bt + m)
    acc = rpc.accounts([pool, curve])
    praw, craw = acc.get(pool), acc.get(curve)
    boost = None
    if praw and len(praw) >= 261:
        boost = int.from_bytes(praw[245:261], "little", signed=True) / 1e9
    flags = [craw[81], craw[82]] if craw and len(craw) > 82 else None
    return {"pool": pool, "mint": mint, "curve": curve, "mig_sig": ev["sig"], "mig_slot": ev["slot"], "mig_bt": bt,
            "cranker": ev.get("cranker"), "seed_sol": ev["seed_sol"], "seed_tok": ev["seed_tok"],
            "creator": creator, "created_bt": created, "reached_start": reached, "curve_pages": pages,
            "wallets": wallets, "trades": rows, "early": early, "marks": marks, "boost": boost,
            "curve_flags": flags, "credits": rpc.credits - c0, "fetched": int(time.time()),
            "parser": 2 if getattr(a, "all_legs", False) else 1}


def order_key(pool: str) -> str:
    return hashlib.md5(pool.encode()).hexdigest()


def cmd_fetch(a) -> None:
    ev_path, out = os.path.join(a.dir, "events.jsonl"), os.path.join(a.dir, "pools.jsonl")
    evs = {}
    for r in read_jsonl(ev_path):
        # several successful migrate_v2 txs per pool (later ones are 'already migrated' no-ops): keep the OLDEST
        if is_real(r, a) and (r["pool"] not in evs or r["slot"] < evs[r["pool"]]["slot"]):
            evs[r["pool"]] = r
    # a pool whose saved curve history stopped at a lower page cap is fetched again (the newest row wins)
    last = latest_rows(read_jsonl(out))
    done = {p for p, r in last.items() if r.get("reached_start") or (r.get("curve_pages") or 0) >= a.curve_pages}
    partial = {p for p, r in last.items() if p not in done}
    bad_path = os.path.join(a.dir, "fetch_errors.jsonl")
    bad = {}
    for r in read_jsonl(bad_path):
        bad[r["pool"]] = bad.get(r["pool"], 0) + 1
    todo = [e for p, e in sorted(evs.items(), key=lambda kv: order_key(kv[0]))
            if p not in done and bad.get(p, 0) < 3 and (not a.partial_only or p in partial)]
    if a.probe:
        todo = todo[:a.probe]
    print("real migrations %d, fetched %d (+%d with cut-off curve history, refetched), to fetch now %d, cap %d "
          "credits, curve pages <= %d" % (len(evs), len(done), len(partial), len(todo), a.max_credits, a.curve_pages),
          flush=True)
    rpc = RPC(a.rps, a.max_credits)
    t0, n = time.time(), 0
    with open(out, "a") as fh, open(bad_path, "a") as fb:
        for ev in todo:
            if rpc.credits + 600 > a.max_credits:
                print("credit cap reached; rerun with a higher --max-credits to continue", flush=True)
                break
            try:
                rec = fetch_pool(rpc, ev, a)
            except CapReached:
                print("credit cap reached", flush=True)
                break
            except Exception as exc:  # noqa: BLE001
                fb.write(json.dumps({"pool": ev["pool"], "err": str(exc)[:200], "t": int(time.time())}) + "\n")
                fb.flush()
                print("  ERR %s %s" % (ev["pool"][:10], str(exc)[:120]), file=sys.stderr, flush=True)
                continue
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")
            fh.flush()
            n += 1
            if a.probe or n % 25 == 0:
                print("  %s trades %d pages %d start %s marks %d/%d boost %s credits %d | total %d pools, %d credits, "
                      "%.0f s" % (rec["pool"][:10], len(rec["trades"]), rec["curve_pages"], rec["reached_start"],
                                  sum(1 for v in rec["marks"].values() if v), len(MARKS), rec["boost"], rec["credits"],
                                  n, rpc.credits, time.time() - t0), flush=True)
    print("done this run: %d pools, %d credits (%.0f per pool), %d calls" % (n, rpc.credits, rpc.credits / max(n, 1),
                                                                             rpc.calls))


# -- features + outcome --------------------------------------------------------------------------------------------
def curve_tokens(S: float, fee_bps: float = 125.0):
    net = S / (1 + fee_bps / 1e4)
    vq_before = VQ_END - net
    return None if vq_before <= VQ0 else K / vq_before - VT_END


def real_sol_from_ata(ata: float) -> float:
    vt = ata + ATA_TO_VT
    return K / vt - VQ0 if vt > 0 else REAL_END


def features(p: dict, cap: float) -> dict | None:
    """Everything known when the curve first has <= cap SOL left (the ride sniper's buy). None if never reachable
    (the final buy jumped over the window)."""
    tr = p["trades"]
    if not tr:
        return None
    cut = None
    for i, r in enumerate(tr):
        left = REAL_END - real_sol_from_ata(r[5])
        if left <= cap:
            cut = i
            break
    if cut is None:
        return None
    left_at = REAL_END - real_sol_from_ata(tr[cut][5])
    reach = left_at > 0.005
    pre = tr[:cut + 1] if reach else tr[:cut]      # if this trade completed the curve we buy before it
    if not pre:
        return None
    t_dec = pre[-1][0]
    f = {"reachable": reach, "left_at": round(left_at, 4)}
    buys = [r for r in pre if r[3] > 0]
    sells = [r for r in pre if r[3] < 0]
    f["n_trades"] = len(pre)
    f["n_buy"], f["n_sell"] = len(buys), len(sells)
    f["uniq_buyers"] = len({r[2] for r in buys})
    f["uniq_wallets"] = len({r[2] for r in pre})
    f["buy_sol"] = sum(r[3] for r in buys)
    f["sell_sol"] = -sum(r[3] for r in sells)
    f["sell_frac"] = f["sell_sol"] / f["buy_sol"] if f["buy_sol"] else None
    f["max_buy"] = max((r[3] for r in buys), default=0.0)
    for w in (60, 300):
        rr = [r for r in pre if r[0] >= t_dec - w]
        b = [r for r in rr if r[3] > 0]
        f["tr_%d" % w] = len(rr)
        f["buy_%d" % w] = sum(r[3] for r in b)
        f["sell_%d" % w] = -sum(r[3] for r in rr if r[3] < 0)
        f["buyers_%d" % w] = len({r[2] for r in b})
        f["maxbuy_%d" % w] = max((r[3] for r in b), default=0.0)
    for frac, name in ((0.5, "t_half"), (0.8, "t_80")):
        hit = next((r[0] for r in pre if real_sol_from_ata(r[5]) >= frac * REAL_END), None)
        f[name] = t_dec - hit if hit is not None else None
    churn = {}
    for r in pre:
        churn[r[2]] = churn.get(r[2], 0) + 1
    f["busy_wallet_share"] = sum(c for c in churn.values() if c >= 10) / len(pre)
    both = {r[2] for r in buys} & {r[2] for r in sells}
    f["round_trip_share"] = len(both) / max(f["uniq_wallets"], 1)
    if not p.get("reached_start"):
        # history stopped at the page cap: whole-life totals would be truncated, keep only what the rows cover
        for k in ("n_trades", "n_buy", "n_sell", "uniq_buyers", "uniq_wallets", "buy_sol", "sell_sol", "sell_frac",
                  "max_buy", "t_half", "t_80", "busy_wallet_share", "round_trip_share"):
            f[k] = None
        for w in (60, 300):
            if pre[0][0] > t_dec - w:
                for k in ("tr_%d", "buy_%d", "sell_%d", "buyers_%d", "maxbuy_%d"):
                    f[k % w] = None
    f["hour"] = time.gmtime(t_dec).tm_hour
    fl = p.get("curve_flags")
    f["mayhem"] = fl[0] if fl else None
    f["cashback"] = fl[1] if fl else None
    if p.get("reached_start"):
        f["age_s"] = t_dec - (p.get("created_bt") or pre[0][0])
        hold = {}
        for r in pre:
            hold[r[2]] = hold.get(r[2], 0.0) + r[4]
        pos = sorted((v for v in hold.values() if v > 1.0), reverse=True)
        f["holders"] = len(pos)
        f["top1"] = pos[0] / SUPPLY if pos else 0.0
        f["top10"] = sum(pos[:10]) / SUPPLY
        cw = p["wallets"].index(p["creator"]) if p.get("creator") in p["wallets"] else None
        t_create = pre[0][0]
        f["dev_buy_sol"] = sum(r[3] for r in pre if r[2] == cw and r[0] <= t_create + 1 and r[3] > 0) \
            if cw is not None else 0.0
        f["dev_share"] = max(hold.get(cw, 0.0), 0.0) / SUPPLY if cw is not None else 0.0
        f["dev_sold"] = int(any(r[2] == cw and r[3] < 0 for r in pre)) if cw is not None else 0
        s0 = pre[0][1]
        f["launch_slot_buyers"] = len({r[2] for r in pre if r[1] == s0 and r[3] > 0})
        f["launch_slot_sol"] = sum(r[3] for r in pre if r[1] == s0 and r[3] > 0)
        early = [r for r in pre if r[0] <= t_create + 10 and r[3] > 0]
        bought = {}
        for r in early:
            bought[r[2]] = bought.get(r[2], 0.0) + r[4]
        tot = sum(bought.values())
        f["snipers_held"] = sum(min(max(hold.get(w, 0.0), 0.0), v) for w, v in bought.items()) / tot if tot else None
    return f


def outcome(p: dict, S: float, hold: int, sl: float, fee_bps: float, fixed: float, tok: float | None = None) -> dict | None:
    if tok is None:
        tok = curve_tokens(S)
    if not tok:
        return None
    seq = [(p["mig_bt"], p["seed_sol"], p["seed_tok"])]
    seq += [(e[0], e[4], e[5]) for e in p.get("early") or []]
    seq += [(v[0], v[2], v[3]) for v in (p.get("marks") or {}).values() if v]
    seq.sort(key=lambda x: x[0])
    boost = p.get("boost")
    if boost is None or boost < 0 or boost > 60:
        boost = max(0.0, REAL_END - p["seed_sol"])
    fee = fee_bps / 1e4

    def val(q, b):
        return min(q, (1 - fee) * (q + boost) * tok / (b + tok))

    def mark_val(t):
        cand = [x for x in seq if x[0] <= p["mig_bt"] + t]
        return val(cand[-1][1], cand[-1][2]) if cand else None

    if not (p.get("marks") or {}).get(str(hold)):
        return None
    out = {"open_net": val(p["seed_sol"], p["seed_tok"]) - S - fixed}
    v_hold = mark_val(hold)
    if v_hold is None:
        return None
    out["hold_net"] = v_hold - S - fixed
    exit_v, sl_hit = v_hold, False
    for t, q, b in seq:
        if t > p["mig_bt"] + hold:
            break
        v = val(q, b)
        if sl and v <= S * (1 - sl / 100.0):
            exit_v, sl_hit = v, True
            break
    out["ride_net"] = exit_v - S - fixed
    out["ride_pct"] = out["ride_net"] / S * 100
    out["sl_hit"] = sl_hit
    out["best_pct"] = max((val(q, b) for t, q, b in seq if t <= p["mig_bt"] + hold), default=v_hold) / S * 100 - 100
    for m in (30, 120, 300, 600, 1800, 3600):
        v = mark_val(m)
        out["net_%d" % m] = (v - S - fixed) / S * 100 if v is not None and (p.get("marks") or {}).get(str(m)) \
            else None
    mig_slot = p.get("mig_slot")
    slot_c = [e for e in p.get("early") or [] if e[1] == mig_slot and e[3] and e[3] > 0]
    out["big_c"] = max((e[3] for e in slot_c), default=0.0)
    return out


def latest_rows(rows) -> dict:
    out = {}
    for r in rows:
        if r.get("pool"):
            out[r["pool"]] = r
    return out


# -- bundled completions: post-migration pool buy (12-21) ------------------------------------------------------------
def bund_info(p: dict, crew_pfx, crew_sizes, tol: float = 0.015):
    """Completion of a curve vs its migration. Returns None when no trade completed the curve in the saved history,
    else dict: bundled (completing slot == migration slot), completer wallet, completing buy SOL, crew flags
    (completer / any buyer in the completing slot matches a crew prefix; completing buy within tol of a crew size),
    and the gate values (rts, top10) at two points: PRE = end of the slot before the completing slot (what the
    sniper's rts tracker holds when the crew fires), ALL = whole curve incl. the completing slot."""
    tr = p.get("trades") or []
    k = next((j for j, r in enumerate(tr) if REAL_END - real_sol_from_ata(r[5]) <= 0.005), None)
    if k is None:
        return None
    s_c = tr[k][1]
    w = p.get("wallets") or []
    wal = lambda r: w[r[2]] if r[2] < len(w) else ""
    comp = wal(tr[k])
    slot_buyers = {wal(r) for r in tr if r[1] == s_c and r[3] > 0}
    crew_w = any(x.startswith(c) for x in slot_buyers | {comp} for c in crew_pfx)
    crew_s = any(abs(tr[k][3] - c) <= tol * c for c in crew_sizes)
    j0 = next((j for j, r in enumerate(tr) if r[1] == s_c), k)

    def gates(rows):
        if not p.get("reached_start") or not rows:
            return None, None
        buys = {r[2] for r in rows if r[3] > 0}
        sells = {r[2] for r in rows if r[3] < 0}
        uniq = {r[2] for r in rows}
        hold = {}
        for r in rows:
            hold[r[2]] = hold.get(r[2], 0.0) + r[4]
        pos = sorted((v for v in hold.values() if v > 1.0), reverse=True)
        return len(buys & sells) / max(len(uniq), 1), sum(pos[:10]) / SUPPLY

    pre = gates(tr[:j0])
    alll = gates(tr[:k + 1])
    return {"bundled": s_c == p.get("mig_slot"), "comp": comp, "comp_sol": tr[k][3], "crew": crew_w or crew_s,
            "crew_w": crew_w, "crew_s": crew_s, "rts_pre": pre[0], "top10_pre": pre[1], "rts_all": alll[0],
            "top10_all": alll[1], "comp_slot": s_c}


def post_mig_path(p: dict, S: float, fee_bps: float, lag: int = 1):
    """Our pool buy of S SOL right after the migration: priced on the state after the first pool tx in a slot >=
    migration slot + lag (the next read; the migration slot's own bundled buys are already in it). Then every later
    early read + the marks, each valued with our buy left in the reserves: (1-fee)*(q+Sn+boost)*tok/b, capped at
    q+Sn. Returns (path [(s after entry, value)], entry source 'early'|'mark', entry bt) or None."""
    ms = p.get("mig_slot")
    if ms is None:
        return None
    boost = p.get("boost")
    if boost is None or boost < 0 or boost > 60:
        boost = max(0.0, REAL_END - p["seed_sol"])
    fee = fee_bps / 1e4
    early = [e for e in p.get("early") or [] if e[4] and e[5]]
    marks = sorted((v for v in (p.get("marks") or {}).values() if v), key=lambda v: v[0])
    seq = [(e[0], e[1], e[4], e[5]) for e in early] + [(v[0], v[1], v[2], v[3]) for v in marks
                                                         if not early or v[0] > early[-1][0]]
    i0 = next((i for i, x in enumerate(seq) if x[1] is not None and x[1] >= ms + lag), None)
    if i0 is None:
        return None
    src = "early" if i0 < len(early) else "mark"
    t0, _s0, q0, b0 = seq[i0]
    sn = S * (1 - fee)
    tok = b0 * sn / (q0 + boost + sn)
    if tok <= 0:
        return None
    path = [(t - t0, min(q + sn, (1 - fee) * (q + sn + boost) * tok / b)) for t, _s, q, b in seq[i0:] if b > 0]
    return path, src, t0


def cmd_bundled(a) -> None:
    """12-21 Jerome: the crews (81miJpcp / AoYJAEAr / DnbG8GxY, fixed buys 2.986 / 3.484 / 3.583 / 4.777 SOL) buy
    their own curve into a migration and pump it, so fire a small POST-MIGRATION buy at their pools; 'the study
    didn't have our two filters on when it was considered a loser after a bundled buy' -> re-run it with them.
    Universe = curves whose completing trade sits in the migration slot (bundled). Entry = pool buy priced on the
    first pool read in slot >= migration + --bund-lag (next-read), exit = hold / SL (from 0 and from +2 s) / trail /
    TP off on the following reads (first ~100 pool txs, then the +5..+3600 s marks). Gates = rts / top10 at the end of
    the slot before the completing slot (PRE; ALL = incl. the completing buy shown once). No new reads."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    evs = {r["pool"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)}
    scale = max(len(evs) / len(raw), 1.0) if evs else 1.0
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    flist = lambda s: [float(x) for x in s.split(",") if x.strip()]
    crew_pfx = [c.strip() for c in a.crew.split(",") if c.strip()]
    crew_sizes = flist(a.crew_sizes)
    S0, H0, SL0, TR0 = a.bund_size, a.bund_hold, a.bund_sl, a.bund_trail
    rts_list = flist(a.bund_rts)
    G10 = a.bund_top10
    info = []
    n_nocomp = 0
    for p in raw:
        b = bund_info(p, crew_pfx, crew_sizes)
        if b is None:
            n_nocomp += 1
            continue
        info.append((p, b, int(p["mig_bt"] >= mid_bt)))
    bund = [x for x in info if x[1]["bundled"]]
    nonb = [x for x in info if not x[1]["bundled"]]
    print("BUNDLED: post-migration pool buy on curves whose completing trade sits in the MIGRATION SLOT. %d pools over "
          "%.1f d (x%.2f to live); %d with a completing trade in the history (%d none), %d bundled (%d crew: completer "
          "/ completing-slot buyer prefix %s or completing buy within 1.5%% of %s SOL), %d not bundled. Half = before / "
          "after %s UTC." % (len(raw), days, scale, len(info), n_nocomp, len(bund), sum(1 for x in bund if x[1]["crew"]),
                             "/".join(crew_pfx), "/".join("%g" % c for c in crew_sizes), len(nonb),
                             time.strftime("%m-%d %H:%M", time.gmtime(mid_bt))))
    print("  Entry = pool state after the first pool tx in slot >= migration + %d (the migration slot's own bundled "
          "buys are in it), buy priced constant product on vault + boost, pool fee %g bps, fixed %.4f SOL per round "
          "trip; exits fill at the %s read. Gates (rts unknown skipped, top10 unknown kept) at the end of the slot BEFORE "
          "the completing slot. Main cell: %g SOL, hold %d s, SL %g, trail %g, TP %s." % (
              a.bund_lag, a.fee_bps, a.fixed, "NEXT" if a.fill == "next" else "tripping", S0, H0, SL0, TR0,
              a.tp or "off"))
    pc = lambda rr: [r[1] / r[0] * 100 for r in rr]

    def nets(group, S=S0, hold=H0, sl=SL0, sl_delay=0.0, trail=TR0, rts=None, g10=None, basis="pre", lag=None):
        out, n_mark, n_cov = [], 0, 0
        for p, b, h in group:
            if not (p.get("marks") or {}).get(str(hold)):
                continue
            if rts is not None:
                r = b["rts_" + basis]
                if r is None or r > rts:
                    continue
            if g10:
                t = b["top10_" + basis]
                if t is not None and t >= g10:
                    continue
            pp = post_mig_path(p, S, a.fee_bps, a.bund_lag if lag is None else lag)
            if not pp:
                continue
            path, src, t0 = pp
            n_mark += src == "mark"
            early = p.get("early") or []
            n_cov += bool(early) and early[-1][0] - t0 < hold
            i, kind = _exit_walk(path, S, hold, sl, trail, sl_delay, a.tp)
            if i is None:
                continue
            v = path[i][1]
            if a.fill == "next" and kind != "hold" and i + 1 < len(path):
                v = path[i + 1][1]
            out.append((S, v - S - a.fixed, h, kind, p, b))
        return out, n_mark, n_cov

    def summ(res, label):
        rr = res[0] if isinstance(res, tuple) else res
        if not rr:
            return "   %-34s n   0" % label
        hh = [[r for r in rr if r[2] == k] for k in (0, 1)]
        m = lambda q: "%+6.1f%%" % statistics.mean(pc(q)) if q else "    n/a"
        kinds = {}
        for r in rr:
            kinds[r[3]] = kinds.get(r[3], 0) + 1
        extra = ""
        if isinstance(res, tuple):
            extra = "  [exits %s; entry on a mark %d; hold past the first-100-tx reads %d]" % (
                " ".join("%s %d" % kv for kv in sorted(kinds.items())), res[1], res[2])
        return ("   %-34s n %3d (%5.1f/d live)  mean %+6.1f%%  med %+6.1f%%  win %3.0f%%  SOL/tr %+.3f  SOL %+7.3f "
                "(%+6.2f/d live)  h1 %s SOL %+.3f | h2 %s SOL %+.3f%s" % (
                    label, len(rr), len(rr) / days * scale, statistics.mean(pc(rr)), statistics.median(pc(rr)),
                    100 * sum(1 for x in pc(rr) if x > 0) / len(rr), sum(r[1] for r in rr) / len(rr),
                    sum(r[1] for r in rr), sum(r[1] for r in rr) / days * scale, m(hh[0]),
                    sum(r[1] for r in hh[0]), m(hh[1]), sum(r[1] for r in hh[1]), extra))

    crew = [x for x in bund if x[1]["crew"]]
    other = [x for x in bund if not x[1]["crew"]]
    bigc = lambda p: max((e[3] for e in p.get("early") or [] if e[1] == p.get("mig_slot") and e[3] and e[3] > 0),
                         default=0.0)
    groups = [("ALL BUNDLED", bund), ("  crew", crew), ("  other bundles", other),
              ("  bundled, buy >= %g SOL in the migration slot" % a.big_sol, [x for x in bund if bigc(x[0]) >= a.big_sol]),
              ("  bundled, no big buy in the migration slot", [x for x in bund if bigc(x[0]) < a.big_sol]),
              ("NOT bundled (control)", nonb)]
    gates = [("unfiltered", None, 0.0)] + [("rts<=%.2f top10<%g" % (r, G10), r, G10) for r in rts_list]
    lab = lambda x: "off" if not x else "%g" % x

    if a.bund_cell:
        r_c = rts_list[0] if rts_list else None
        nob = [x for x in bund if bigc(x[0]) < a.big_sol]
        print("\n== TESTER CELL: bundled, no buy >= %g SOL in the migration slot, %s, lag %d, hold %d s, SL %s, "
              "trail %s (SL from 0), per size:" % (
                  a.big_sol, "rts<=%.2f top10<%g" % (r_c, G10) if r_c is not None else "unfiltered",
                  a.bund_lag, H0, lab(SL0), lab(TR0)))
        for gname, grp in (("no-big bundles", nob), ("  crew", [x for x in nob if x[1]["crew"]]),
                           ("  other", [x for x in nob if not x[1]["crew"]])):
            print("  " + gname.strip() + ":")
            for s_ in flist(a.bund_sizes):
                print(summ(nets(grp, S=s_, rts=r_c, g10=G10), "%g SOL" % s_))
    print("\n== MAIN CELL by group x gate, SL from 0 / from +2 s:")
    for gname, grp in groups:
        print("  " + gname.strip() + ":")
        for glab, r, g in gates:
            print(summ(nets(grp, rts=r, g10=g), glab + " SL from 0"))
            print(summ(nets(grp, rts=r, g10=g, sl_delay=2.0), glab + " SL from +2s"))
    r_main = rts_list[0] if rts_list else None
    gm = "rts<=%.2f top10<%g" % (r_main, G10) if r_main is not None else "unfiltered"
    print("\n== gates on the WHOLE curve incl. the completing buy (ALL basis), main cell, SL from 0:")
    for gname, grp in groups[:5]:
        print(summ(nets(grp, rts=r_main, g10=G10, basis="all"), gname.strip()[:20] + " " + gm))
    for gname, grp in (("ALL BUNDLED", bund), ("crew", crew), ("other bundles", other)):
        print("\n== %s, %s, SL from 0 (one knob at a time):" % (gname, gm))
        print("  size sweep:")
        for s in flist(a.bund_sizes):
            print(summ(nets(grp, S=s, rts=r_main, g10=G10), "%g SOL" % s))
        print("  hold sweep:")
        for hd in [int(x) for x in flist(a.bund_holds)]:
            print(summ(nets(grp, hold=hd, rts=r_main, g10=G10), "hold %d s" % hd))
        print("  trail sweep:")
        for t in flist(a.bund_trails):
            print(summ(nets(grp, trail=t, rts=r_main, g10=G10), "trail " + lab(t)))
        print("  SL sweep:")
        for s in flist(a.sls):
            print(summ(nets(grp, sl=s, rts=r_main, g10=G10), "SL " + lab(s)))
        print("  entry lag (slots after the migration):")
        for lg in (1, 2, 3):
            print(summ(nets(grp, rts=r_main, g10=G10, lag=lg), "lag %d" % lg))
        print(summ(nets(grp, sl=0, trail=0, rts=r_main, g10=G10), "no SL / trail (plain hold)"))
    if a.bund_dump:
        rr = nets(bund, rts=None, g10=0.0)[0]
        print("\n== every bundled trade, main cell unfiltered (pool, mig UTC, completer, comp SOL, crew, rts pre, "
              "top10 pre, exit, net %):")
        for r in sorted(rr, key=lambda r: r[4]["mig_bt"]):
            p, b = r[4], r[5]
            print("   %s  %s  %s  %6.3f  %-4s  %s  %s  %-5s  %+6.1f%%" % (
                p["pool"][:8], time.strftime("%m-%d %H:%M", time.gmtime(p["mig_bt"])), (b["comp"] or "?")[:8],
                b["comp_sol"], "CREW" if b["crew"] else "-",
                "%.2f" % b["rts_pre"] if b["rts_pre"] is not None else " n/a",
                "%.2f" % b["top10_pre"] if b["top10_pre"] is not None else " n/a", r[3], r[1] / r[0] * 100))


def load(a):
    pools = []
    for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values():
        f = features(p, a.cap)
        if f is None:
            continue
        o = outcome(p, a.size, a.hold, a.sl, a.fee_bps, a.fixed)
        if o is None:
            continue
        pools.append({"pool": p["pool"], "mint": p["mint"], "bt": p["mig_bt"], "f": f, "o": o,
                      "partial": not p.get("reached_start")})
    pools.sort(key=lambda r: r["bt"])
    return pools


# -- report --------------------------------------------------------------------------------------------------------
FEATS = ["age_s", "n_trades", "n_buy", "n_sell", "uniq_buyers", "uniq_wallets", "buy_sol", "sell_sol", "sell_frac",
         "max_buy", "tr_60", "buy_60", "sell_60", "buyers_60", "maxbuy_60", "tr_300", "buy_300", "sell_300",
         "buyers_300", "maxbuy_300", "t_half", "t_80", "busy_wallet_share", "round_trip_share", "holders", "top1",
         "top10", "dev_buy_sol", "dev_share", "dev_sold", "launch_slot_buyers", "launch_slot_sol", "snipers_held",
         "hour", "mayhem", "cashback"]


def stats(vals: list) -> str:
    if not vals:
        return "n    0"
    wins = sum(1 for v in vals if v > 0) / len(vals) * 100
    return "n %4d  mean %+7.1f%%  median %+7.1f%%  win %3.0f%%" % (len(vals), statistics.mean(vals),
                                                                  statistics.median(vals), wins)


def y(r):
    return r["o"]["ride_pct"]


def quantile_cuts(vals, k):
    s = sorted(vals)
    return sorted({s[min(len(s) - 1, int(len(s) * i / k))] for i in range(1, k)})


def rule_hits(rows, f, op, c):
    out = []
    for r in rows:
        v = r["f"].get(f)
        if v is None:
            continue
        if (op == ">=" and v >= c) or (op == "<=" and v <= c):
            out.append(r)
    return out


def single_rules(rows, min_n):
    rules = []
    for f in FEATS:
        vals = [r["f"].get(f) for r in rows if r["f"].get(f) is not None]
        if len(vals) < min_n:
            continue
        for c in quantile_cuts(vals, 10):
            for op in (">=", "<="):
                h = rule_hits(rows, f, op, c)
                if len(h) >= min_n:
                    rules.append(((f, op, c), statistics.mean(y(r) for r in h), len(h)))
    rules.sort(key=lambda x: -x[1])
    return rules


def pair_hits(rows, r1, r2):
    a = {id(r) for r in rule_hits(rows, *r1)}
    return [r for r in rule_hits(rows, *r2) if id(r) in a]


def pick_and_score(train, test, min_n, top=8):
    singles = single_rules(train, min_n)
    best = singles[:top]
    pairs = []
    pool = [s[0] for s in singles[:30]]
    for i in range(len(pool)):
        for j in range(i + 1, len(pool)):
            if pool[i][0] == pool[j][0]:
                continue
            h = pair_hits(train, pool[i], pool[j])
            if len(h) >= min_n:
                pairs.append(((pool[i], pool[j]), statistics.mean(y(r) for r in h), len(h)))
    pairs.sort(key=lambda x: -x[1])
    return best, pairs[:top]


def fmt_rule(rule):
    if isinstance(rule[0], tuple):
        return " AND ".join(fmt_rule(x) for x in rule)
    f, op, c = rule
    return "%s %s %s" % (f, op, ("%.4g" % c))


def cmd_report(a) -> None:
    rows = load(a)
    raw = list(latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values())
    print("pump.fun graduations, pumps vs fades (gradfilter.py). Ride trade: last %g SOL of the curve, sell at "
          "+%d s after the migration or SL %g%% on reads; pool fee %g bps, fixed %.4f SOL" % (
              a.size, a.hold, a.sl, a.fee_bps, a.fixed))
    print("fetched %d real migrations; usable %d (curve had <= %g SOL left at some point and the pool path reaches "
          "+%d s); partial curve history %d" % (len(raw), len(rows), a.cap, a.hold,
                                                sum(1 for r in rows if r["partial"])))
    if not rows:
        return
    n_unreach = sum(1 for r in rows if not r["f"]["reachable"])
    print("final buy jumped over the %g SOL window (sniper can't buy; priced as if bought just before it): %d" % (
        a.cap, n_unreach))
    if a.reachable_only:
        rows = [r for r in rows if r["f"]["reachable"]]
        print("--reachable-only: %d rows" % len(rows))
    t0, t1 = rows[0]["bt"], rows[-1]["bt"]
    print("migrations %s .. %s UTC (%.1f d), ~%.0f real migrations/day in this sample\n" % (
        time.strftime("%m-%d %H:%M", time.gmtime(t0)), time.strftime("%m-%d %H:%M", time.gmtime(t1)),
        (t1 - t0) / 86400, len(rows) / max((t1 - t0) / 86400, 1e-9)))

    big = [r for r in rows if r["o"]["big_c"] >= a.big_sol]
    nobig = [r for r in rows if r["o"]["big_c"] < a.big_sol]
    print("== BASE (ride % = net / size)")
    print("  all                 %s  SL hit %3.0f%%" % (stats([y(r) for r in rows]),
                                                       100 * sum(r["o"]["sl_hit"] for r in rows) / len(rows)))
    print("  no big buy in mig slot %s   <- the class our ride gets (we complete, no rival bundle)" % stats(
        [y(r) for r in nobig]))
    print("  big buy >= %g SOL       %s" % (a.big_sol, stats([y(r) for r in big])))
    print("  hold only (no SL)   %s" % stats([r["o"]["hold_net"] / a.size * 100 for r in rows]))
    print("  sold at the opening %s" % stats([r["o"]["open_net"] / a.size * 100 for r in rows]))
    for m in (30, 120, 300, 600, 1800, 3600):
        v = [r["o"]["net_%d" % m] for r in rows if r["o"].get("net_%d" % m) is not None]
        print("  plain hold +%4d s   %s" % (m, stats(v)))
    pumps = sum(1 for r in rows if y(r) >= 20)
    fades = sum(1 for r in rows if r["o"]["sl_hit"] or y(r) <= -20)
    print("  pumps (ride >= +20%%) %d (%.0f%%), fades (SL or <= -20%%) %d (%.0f%%)\n" % (
        pumps, 100 * pumps / len(rows), fades, 100 * fades / len(rows)))

    base = rows if not a.no_big_only else nobig
    if a.no_big_only:
        print("--no-big-only: features and rules on the %d no-big-buy pools\n" % len(base))
    half = len(base) // 2
    h1, h2 = base[:half], base[half:]
    i1 = {id(r) for r in h1}
    print("== EACH FEATURE in fifths (ride %: mean / median / win, pumps %, fades %; both time halves)")
    for f in FEATS:
        vals = [r["f"].get(f) for r in base if r["f"].get(f) is not None]
        if len(vals) < 25:
            continue
        cuts = quantile_cuts(vals, 5)
        edges = [-float("inf")] + cuts + [float("inf")]
        print("  %s (n %d)" % (f, len(vals)))
        for i in range(len(edges) - 1):
            lo, hi = edges[i], edges[i + 1]
            sel = [r for r in base if r["f"].get(f) is not None and lo <= r["f"][f] < hi] if i < len(edges) - 2 \
                else [r for r in base if r["f"].get(f) is not None and r["f"][f] >= lo]
            if not sel:
                continue
            s1 = [y(r) for r in sel if id(r) in i1]
            s2 = [y(r) for r in sel if id(r) not in i1]
            pu = 100 * sum(1 for r in sel if y(r) >= 20) / len(sel)
            fa = 100 * sum(1 for r in sel if r["o"]["sl_hit"] or y(r) <= -20) / len(sel)
            print("    %10s..%-10s n %4d mean %+6.1f med %+6.1f win %3.0f%%  pump %3.0f%% fade %3.0f%%  "
                  "h1 %+6.1f h2 %+6.1f" % (
                      "%.4g" % lo if lo != -float("inf") else "min", "%.4g" % hi if hi != float("inf") else "max",
                      len(sel), statistics.mean(y(r) for r in sel), statistics.median(y(r) for r in sel),
                      100 * sum(1 for r in sel if y(r) > 0) / len(sel), pu, fa,
                      statistics.mean(s1) if s1 else float("nan"), statistics.mean(s2) if s2 else float("nan")))

    min_n = max(a.min_n, int(len(h1) * 0.1))
    print("\n== RULES picked on one half (best mean ride %%, n >= %d), scored on the other" % min_n)
    for name, tr, te in (("early -> late", h1, h2), ("late -> early", h2, h1)):
        best, pairs = pick_and_score(tr, te, min_n)
        print("  %s   (train base %s | test base %s)" % (name, stats([y(r) for r in tr]), stats([y(r) for r in te])))
        for label, lst in (("single", best), ("pair", pairs)):
            for rule, m_in, n_in in lst:
                h = pair_hits(te, *rule) if label == "pair" else rule_hits(te, *rule)
                print("    %-6s %-70s train %+6.1f%% n %3d | TEST %s" % (label, fmt_rule(rule)[:70], m_in, n_in,
                                                                         stats([y(r) for r in h])))
    print("\n== SHUFFLED CONTROL: same picking on half 1 with the outcomes shuffled (%d runs): best train mean "
          "shows how much a rule gains from picking alone" % a.shuffles)
    rng = random.Random(7)
    best_in = []
    for _ in range(a.shuffles):
        ys = [y(r) for r in h1]
        rng.shuffle(ys)
        fake = [{"f": r["f"], "o": dict(r["o"], ride_pct=v)} for r, v in zip(h1, ys)]
        s = single_rules(fake, min_n)
        best_in.append(s[0][1] if s else float("nan"))
    print("  best single rule on shuffled half 1: median %+.1f%%, max %+.1f%% (real half-1 base %+.1f%%)" % (
        statistics.median(best_in), max(best_in), statistics.mean(y(r) for r in h1)))
    if a.dump:
        print("\n== ROWS (time order)")
        for r in base:
            f, o = r["f"], r["o"]
            print("  %s %s ride %+6.1f%% sl %d best %+6.1f big_c %6.1f age %s buyers %s top10 %s dev %s t_80 %s" % (
                time.strftime("%m-%d %H:%M", time.gmtime(r["bt"])), r["mint"][:8], o["ride_pct"], o["sl_hit"],
                o["best_pct"], o["big_c"], f.get("age_s"), f.get("uniq_buyers"), _r(f.get("top10")),
                _r(f.get("dev_share")), f.get("t_80")))


def early_tokens(ata_after: float, S: float, fee_bps: float = 125.0) -> float | None:
    """Tokens for S SOL bought on the curve right after a trade that left its token account at ata_after."""
    vt = ata_after + ATA_TO_VT
    if vt <= VT_END:
        return None
    vq = K / vt
    net = S / (1 + fee_bps / 1e4)
    left_vq = VQ_END - vq
    if net >= left_vq:                     # S would complete the curve: only the remainder is bought
        return vt - VT_END
    return vt - K / (vq + net)


def window_rows(p: dict, X: float, a):
    """Entry the first time the curve has <= X SOL left. Returns (features, complete-mode outcome,
    early-mode outcome, gap_s to the next curve trade, wait_s to completion) or None if never inside the window
    before the completing trade."""
    tr = p["trades"]
    if not tr:
        return None
    i = next((k for k, r in enumerate(tr) if REAL_END - real_sol_from_ata(r[5]) <= X), None)
    if i is None:
        return None
    if not getattr(a, "same_slot", False):
        # 12-21 Jerome approved (reach1: 70 of 152 cap-6 rides entered on a state that only existed inside the
        # completing slot): a WS push shows the curve at the END of a slot, so the entry is the last trade of the slot
        # that first left <= X; if that slot completed the curve, it was never reachable. --same-slot = old entry.
        s_i = tr[i][1]
        while i + 1 < len(tr) and tr[i + 1][1] == s_i:
            i += 1
    left = REAL_END - real_sol_from_ata(tr[i][5])
    if left <= 0.005:                      # this trade (or its slot) jumped from > X to complete: never reachable at X
        return None
    f = features(p, X)
    if f is None:
        return None
    t_i = tr[i][0]
    nxt = tr[i + 1][0] if i + 1 < len(tr) else p["mig_bt"]
    S_c = left * (1 + a.fee_bps / 1e4)                       # complete mode: we buy the whole remainder
    oc = outcome(p, S_c, a.hold, a.sl, a.fee_bps, a.fixed)
    S_e = min(a.size, S_c)                                   # early mode: fixed size, someone else completes
    oe = outcome(p, S_e, a.hold, a.sl, a.fee_bps, a.fixed, tok=early_tokens(tr[i][5], S_e, a.fee_bps))
    if oc is None or oe is None:
        return None
    t_end = next((r[0] for r in tr[i:] if REAL_END - real_sol_from_ata(r[5]) <= 0.005), p["mig_bt"])
    return f, (S_c, oc), (S_e, oe), nxt - t_i, t_end - t_i


def cmd_windows(a) -> None:
    """12-19 Jerome 'how do we reach it?': what bigger windows reach and return, complete vs early entry,
    with the round_trip_share filter inside each window."""
    raw = list(latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values())
    raw = [p for p in raw if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9) if raw else 1
    caps = [float(x) for x in a.windows.split(",")]
    print("WINDOWS: entry the first time the curve has <= X SOL left (WS push), hold %d s after the migration, "
          "SL %g%%, pool fee %g bps, fixed %.4f SOL. %d fetched pools over %.1f d (fair sample)." % (
              a.hold, a.sl, a.fee_bps, a.fixed, len(raw), days))
    print("  COMPLETE = we buy the whole remainder (<= X SOL) and complete the curve (the live ride, bigger cap).")
    print("  EARLY    = we buy %g SOL at <= X left and wait for someone else to complete. CAVEAT: only curves that "
          "DID complete are in this data; curves that reached X left and then died are missing, so EARLY is "
          "biased up and the bias grows with X." % a.size)
    print("  rows = pools with no big (>= %g SOL) buy in the migration slot (our class); 'rts' = round_trip_share "
          "at entry; half = first / second half of the sample in time.\n" % a.big_sol)
    for X in caps:
        rows = []
        for p in raw:
            w = window_rows(p, X, a)
            if w is None:
                continue
            rows.append((p, w))
        nb = [(p, w) for p, w in rows if w[1][1]["big_c"] < a.big_sol]
        print("== X = %g SOL: reachable %d of %d (%.0f%%, ~%.0f/day), no-big %d" % (
            X, len(rows), len(raw), 100 * len(rows) / max(len(raw), 1), len(rows) / days, len(nb)))
        if not nb:
            continue
        gaps = sorted(w[3] for p, w in nb)
        waits = sorted(w[4] for p, w in nb)
        print("   time to the next curve trade after entry: median %.0f s, <= 1 s %.0f%% (we must land first); "
              "entry -> completion median %.0f s, p90 %.0f s" % (
                  statistics.median(gaps), 100 * sum(1 for g in gaps if g <= 1) / len(gaps),
                  statistics.median(waits), waits[int(len(waits) * 0.9)]))
        half = len(nb) // 2
        for mode, k in (("COMPLETE", 1), ("EARLY", 2)):
            size = [w[k][0] for p, w in nb]
            print("   %-8s mean size %.2f SOL" % (mode, statistics.mean(size)))
            for label, sel in (("all", nb),
                               ("rts <= %.2f" % a.rts, [x for x in nb if x[1][0].get("round_trip_share") is not None
                                                     and x[1][0]["round_trip_share"] <= a.rts]),
                               ("rts >  %.2f" % a.rts, [x for x in nb if x[1][0].get("round_trip_share") is not None
                                                     and x[1][0]["round_trip_share"] > a.rts])):
                if not sel:
                    continue
                pct = [w[k][1]["ride_pct"] for p, w in sel]
                sol = [w[k][1]["ride_net"] for p, w in sel]
                ids = {id(x) for x in nb[:half]}
                h1 = [w[k][1]["ride_pct"] for x in sel for p, w in [x] if id(x) in ids]
                h2 = [w[k][1]["ride_pct"] for x in sel for p, w in [x] if id(x) not in ids]
                print("     %-12s %s  SOL/trade %+.4f  SOL/day %+.2f  half %+.1f / %+.1f" % (
                    label, stats(pct), statistics.mean(sol), sum(sol) / days,
                    statistics.mean(h1) if h1 else float("nan"), statistics.mean(h2) if h2 else float("nan")))
        print()


def _ols(xs, ys):
    """y = a + b x; returns a, b, se_b."""
    n = len(xs)
    if n < 3:
        return float("nan"), float("nan"), float("nan")
    mx, my = statistics.mean(xs), statistics.mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return my, float("nan"), float("nan")
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    a = my - b * mx
    res = sum((y - a - b * x) ** 2 for x, y in zip(xs, ys))
    return a, b, (res / (n - 2) / sxx) ** 0.5


def cmd_sizing(a) -> None:
    """12-19 Jerome: 'regression analysis on how much SOL we should load'. COMPLETE ride (buy the whole remainder
    when <= cap SOL is left), rts <= --rts, no-big class, cap grid --grid; per cap: trades/day, size, return, SOL/trade,
    SOL/day by half, marginal SOL/day per extra SOL of cap; then OLS of ride % on bag size."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    lo, hi, st = (float(x) for x in a.grid.split(":"))
    caps = []
    x = lo
    while x <= hi + 1e-9:
        caps.append(round(x, 4))
        x += st
    print("SIZING: COMPLETE ride = buy the whole remainder when the curve first has <= CAP SOL left, hold %d s, SL %g%%, "
          "no-big class, filter round_trip_share <= %.2f%s. %d pools over %.1f d; half = before / after %s UTC.\n" % (
              a.hold, a.sl, a.rts, "" if a.rts < 1 else " (off)", len(raw), days,
              time.strftime("%m-%d %H:%M", time.gmtime(mid_bt))))
    print("  wallet = cap x 1.0125 + 0.05 SOL; Sharpe = mean / stdev of DAILY SOL P&L (UTC days, days with no trade "
          "count as 0) x sqrt(365); %/day = SOL/day / wallet.")
    print("  %5s %6s %5s %6s %6s %8s %8s %5s %9s %8s %8s %8s %7s %8s %6s %6s %6s %7s" % (
        "cap", "wallet", "n", "/day", "size", "mean%", "med%", "win", "SOL/tr", "SOL/day", "h1/day", "h2/day", "worst",
        "dSOL/d", "Sharpe", "Sh h1", "Sh h2", "%/day"))
    day0 = int(raw[0]["mig_bt"] // 86400)
    nday = int(raw[-1]["mig_bt"] // 86400) - day0 + 1
    mid_day = int(mid_bt // 86400) - day0

    def sharpe(sel_, d_lo, d_hi):
        daily = [0.0] * nday
        for p_, S_, o_ in sel_:
            daily[int(p_["mig_bt"] // 86400) - day0] += o_["ride_net"]
        part = daily[d_lo:d_hi]
        if len(part) < 3:
            return float("nan")
        sd = statistics.pstdev(part)
        return statistics.mean(part) / sd * 365 ** 0.5 if sd > 0 else float("nan")
    best_sh = None
    prev = None
    best = None
    rows_by_cap = {}
    for X in caps:
        sel = []
        for p in raw:
            w = window_rows(p, X, a)
            if w is None or w[1][1]["big_c"] >= a.big_sol:
                continue
            r = w[0].get("round_trip_share")
            if r is None or r > a.rts:
                continue
            sel.append((p, w[1][0], w[1][1]))
        rows_by_cap[X] = sel
        if not sel:
            print("  %5.1f     0" % X)
            continue
        pct = [o["ride_pct"] for _, S, o in sel]
        sol = [o["ride_net"] for _, S, o in sel]
        d1 = max((mid_bt - raw[0]["mig_bt"]) / 86400, 1e-9)
        d2 = max((raw[-1]["mig_bt"] - mid_bt) / 86400, 1e-9)
        h1 = sum(o["ride_net"] for p, S, o in sel if p["mig_bt"] < mid_bt) / d1
        h2 = sum(o["ride_net"] for p, S, o in sel if p["mig_bt"] >= mid_bt) / d2
        perday = sum(sol) / days
        marg = (perday - prev[1]) / (X - prev[0]) if prev else float("nan")
        prev = (X, perday)
        if best is None or perday > best[1]:
            best = (X, perday)
        wallet = X * 1.0125 + 0.05
        sh, sh1, sh2 = sharpe(sel, 0, nday), sharpe(sel, 0, mid_day), sharpe(sel, mid_day, nday)
        if sh == sh and (best_sh is None or sh > best_sh[1]):
            best_sh = (X, sh, wallet)
        print("  %5.1f %6.2f %5d %6.1f %6.2f %+8.1f %+8.1f %4.0f%% %+9.4f %+8.2f %+8.2f %+8.2f %+7.2f %+8.2f %6.2f "
              "%6.2f %6.2f %+6.2f%%" % (
                  X, wallet, len(sel), len(sel) / days, statistics.mean(S for _, S, _o in sel), statistics.mean(pct),
                  statistics.median(pct), 100 * sum(1 for v in pct if v > 0) / len(pct), statistics.mean(sol), perday,
                  h1, h2, min(sol), marg, sh, sh1, sh2, 100 * perday / wallet))
    if best:
        print("\n  SOL/day peaks at cap %.1f (%+.2f SOL/day). dSOL/d = extra SOL/day per extra SOL of cap; when it drops "
              "towards 0 the extra size adds little." % best)
    if best_sh:
        print("  Sharpe peaks at cap %.1f (Sharpe %.2f, wallet %.2f SOL). Sharpe on %d days only: treat differences "
              "under ~0.5 as noise." % (best_sh[0], best_sh[1], best_sh[2], nday))
    big = rows_by_cap.get(caps[-1]) or []
    if len(big) >= 10:
        xs = [S for _, S, _o in big]
        ys = [o["ride_pct"] for _, S, o in big]
        a0, b, se = _ols(xs, ys)
        print("\n== REGRESSION on the cap %.1f set (every trade sized by the remainder it found, n %d): ride %% = %+.2f "
              "%+.2f x size  (slope se %.2f, t %.1f)" % (caps[-1], len(big), a0, b, se, b / se if se else float("nan")))
        for name, part in (("half 1", [r for r in big if r[0]["mig_bt"] < mid_bt]),
                           ("half 2", [r for r in big if r[0]["mig_bt"] >= mid_bt])):
            a1, b1, se1 = _ols([S for _, S, _o in part], [o["ride_pct"] for _, S, o in part])
            print("   %s n %3d: %+.2f %+.2f x size (se %.2f)" % (name, len(part), a1, b1, se1))
        for lo_s, hi_s in ((0, 1), (1, 2), (2, 3), (3, 5), (5, 7.5), (7.5, 1e9)):
            b_ = [o for _, S, o in big if lo_s <= S < hi_s]
            if b_:
                print("   size %4.1f-%-5s n %3d  mean %+6.1f%%  median %+6.1f%%  SOL/trade %+.4f" % (
                    lo_s, ("%.1f" % hi_s) if hi_s < 1e9 else "max", len(b_),
                    statistics.mean(o["ride_pct"] for o in b_), statistics.median(o["ride_pct"] for o in b_),
                    statistics.mean(o["ride_net"] for o in b_)))
    print("\n  Wallet to hold for a cap C: C x 1.0125 (curve fee) + ~0.01 SOL (token account rent, priority, tips) + "
          "reserve; one open trade at a time. Worst single trade above is the realised floor in this sample (SL is "
          "checked on reads, so a fast crash can exit below -%g%%)." % a.sl)


def ride_path(p: dict, S: float, fee_bps: float, tok: float | None = None):
    """(t_after_migration_s, bag value SOL) for every pool read we have: opening reserves, the first ~100 pool txs,
    then the marks. Same pricing as outcome() (vault + boost, pool fee)."""
    if tok is None:
        tok = curve_tokens(S)
    if not tok:
        return None
    seq = [(p["mig_bt"], p["seed_sol"], p["seed_tok"])]
    seq += [(e[0], e[4], e[5]) for e in p.get("early") or []]
    seq += [(v[0], v[2], v[3]) for v in (p.get("marks") or {}).values() if v]
    seq.sort(key=lambda x: x[0])
    boost = p.get("boost")
    if boost is None or boost < 0 or boost > 60:
        boost = max(0.0, REAL_END - p["seed_sol"])
    fee = fee_bps / 1e4
    return [(t - p["mig_bt"], min(q, (1 - fee) * (q + boost) * tok / (b + tok))) for t, q, b in seq]


def exit_rule(path, S: float, fixed: float, hold: int, sl: float, tp: float, trail: float, sl_delay: float = 0.0):
    """Walk the reads up to the hold: SL (value <= cost x (1 - sl)), TP (>= cost x (1 + tp)), trailing (<= peak x
    (1 - trail), armed once the bag is above cost) fill AT the read that trips them; else the last read <= hold.
    sl_delay (12-19, Jerome after AspeYeNt / 3is7YNTe stopped out on the first reads, then pumped): the SL is only
    checked on reads at t >= sl_delay s after the migration (trail / TP unchanged).
    Returns (net SOL, exit kind)."""
    peak, last = None, None
    for t, v in path:
        if t > hold:
            break
        last = v
        if sl and t >= sl_delay and v <= S * (1 - sl / 100.0):
            return v - S - fixed, "sl"
        if tp and v >= S * (1 + tp / 100.0):
            return v - S - fixed, "tp"
        if trail and peak is not None and peak > S and v <= peak * (1 - trail / 100.0):
            return v - S - fixed, "trail"
        peak = v if peak is None else max(peak, v)
    return (last - S - fixed, "hold") if last is not None else (None, None)


def cmd_exits(a) -> None:
    """12-19 Jerome: 'best SL and TP and hold settings' for the live COMPLETE ride (cap, rts filter, no-big class).
    Grid hold x SL x TP x trailing on every pool read we hold, n + both halves per cell, pick = best WORSE half."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    holds = [int(x) for x in a.holds.split(",")]
    sls = [float(x) for x in a.sls.split(",")]
    tps = [float(x) for x in a.tps.split(",")]
    trails = [float(x) for x in a.trails.split(",")]
    hmax = max(holds)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    print("EXITS: COMPLETE ride (buy the whole remainder at <= CAP SOL left), no-big class, round_trip_share <= %.2f, "
          "pool fee %g bps, fixed %.4f SOL. %d pools over %.1f d; half = before / after %s UTC." % (
              a.rts, a.fee_bps, a.fixed, len(raw), days, time.strftime("%m-%d %H:%M", time.gmtime(mid_bt))))
    print("  Reads = opening reserves + the pool's first ~100 txs (fine path) + marks %s s (coarse after that). SL / TP /"
          " trailing fill AT the read that trips them: a TP is optimistic when price gaps through it, an SL "
          "optimistic in a fast crash. Trailing arms once the bag is above cost. 'worse half' = min(h1 mean, h2 "
          "mean): the pick column.\n" % ",".join(str(m) for m in MARKS))
    for cap in [float(x) for x in a.caps.split(",")]:
        sel = []
        for p in raw:
            if not (p.get("marks") or {}).get(str(hmax)):
                continue
            w = window_rows(p, cap, a)
            if w is None or w[1][1]["big_c"] >= a.big_sol:
                continue
            r = w[0].get("round_trip_share")
            if r is None or r > a.rts:
                continue
            S = w[1][0]
            path = ride_path(p, S, a.fee_bps)
            if path:
                sel.append((p, S, path))
        n1 = sum(1 for p, _S, _x in sel if p["mig_bt"] < mid_bt)
        print("== CAP %.1f SOL: n %d (h1 %d / h2 %d, %.1f/day), mean size %.2f SOL" % (
            cap, len(sel), n1, len(sel) - n1, len(sel) / days,
            statistics.mean(S for _p, S, _x in sel) if sel else 0))
        if len(sel) < 5:
            print("   too few trades\n")
            continue
        cov = sorted(max((t for t, _v in path if t <= hmax), default=0) for _p, _S, path in sel)
        fine = sorted(max(((e[0] - p["mig_bt"]) for e in p.get("early") or []), default=0) for p, _S, _x in sel)
        print("   fine path (first ~100 pool txs) reaches median +%.0f s after the migration (p25 +%.0f s); later "
              "exits only see the marks." % (statistics.median(fine), fine[len(fine) // 4]))
        cells = []
        for H in holds:
            for sl in sls:
                for tp in tps:
                    for tr in trails:
                        pct, sol, h1, h2, kinds = [], [], [], [], {}
                        for p, S, path in sel:
                            net, kind = exit_rule(path, S, a.fixed, H, sl, tp, tr)
                            if net is None:
                                continue
                            pc = net / S * 100
                            pct.append(pc)
                            sol.append(net)
                            (h1 if p["mig_bt"] < mid_bt else h2).append(pc)
                            kinds[kind] = kinds.get(kind, 0) + 1
                        if len(pct) < 5 or not h1 or not h2:
                            continue
                        m1, m2 = statistics.mean(h1), statistics.mean(h2)
                        cells.append({"H": H, "sl": sl, "tp": tp, "tr": tr, "n": len(pct), "mean": statistics.mean(pct),
                                      "med": statistics.median(pct), "win": sum(1 for v in pct if v > 0) / len(pct),
                                      "sol": statistics.mean(sol), "day": sum(sol) / days, "h1": m1, "h2": m2,
                                      "worse": min(m1, m2), "worst": min(pct), "kinds": kinds})

        def line(c, tag=""):
            k = c["kinds"]
            return ("   %-5s hold %4d SL %3s TP %3s trail %3s | n %3d mean %+6.1f%% med %+6.1f%% win %3.0f%% SOL/tr %+.4f "
                    "SOL/day %+.3f | h1 %+6.1f h2 %+6.1f worse %+6.1f | worst %+6.1f%% | exits sl %d tp %d trail %d "
                    "hold %d" % (tag, c["H"], "off" if not c["sl"] else "%g" % c["sl"],
                                 "off" if not c["tp"] else "%g" % c["tp"], "off" if not c["tr"] else "%g" % c["tr"],
                                 c["n"], c["mean"], c["med"], 100 * c["win"], c["sol"], c["day"], c["h1"], c["h2"],
                                 c["worse"], c["worst"], k.get("sl", 0), k.get("tp", 0), k.get("trail", 0),
                                 k.get("hold", 0)))
        live = [c for c in cells if c["H"] == 60 and c["sl"] == 20 and not c["tp"] and not c["tr"]]
        if live:
            print(line(live[0], "LIVE"))
        for spec in (a.show or "").split(","):
            if not spec.strip():
                continue
            try:
                H, sl, tp, tr = [float(x) for x in spec.split("/")]
            except ValueError:
                print("   bad --show %r (want HOLD/SL/TP/TRAIL, 0 = off)" % spec)
                continue
            hit = [c for c in cells if c["H"] == H and c["sl"] == sl and c["tp"] == tp and c["tr"] == tr]
            print(line(hit[0], "SHOW") if hit else "   SHOW  %s: not in the grid (add it to --holds/--sls/--tps/--trails)"
                  % spec)
        def distinct(order, k):
            """Cells whose TP / trailing never trip give the same trades as a simpler cell: show the simplest once
            (grid order = hold, SL, TP, trail ascending, so the first seen is the simplest)."""
            seen, out, hid = set(), [], 0
            simple = {(c["n"], round(c["mean"], 4), round(c["h1"], 4), round(c["h2"], 4)): c for c in reversed(cells)}
            for c in order:
                key = (c["n"], round(c["mean"], 4), round(c["h1"], 4), round(c["h2"], 4))
                if key in seen:
                    hid += 1
                    continue
                seen.add(key)
                out.append(simple[key])
                if len(out) >= k:
                    break
            return out, hid
        if a.sl_delays:
            sl_delay_table(sel, a, mid_bt, days, sls)
        top, hid = distinct(sorted(cells, key=lambda c: -c["worse"]), a.top)
        print("   -- top %d by WORSE half (PASS = both halves > 0); %d same-result cells hidden --" % (len(top), hid))
        for c in top:
            print(line(c, "PASS" if c["worse"] > 0 else ""))
        top, hid = distinct(sorted(cells, key=lambda c: -c["day"]), 8)
        print("   -- top %d by SOL/day (for reference; may rest on one half) --" % len(top))
        for c in top:
            print(line(c))
        print("   -- hold x SL (TP off, trail off): mean% (h1/h2) --")
        print("   %6s " % "hold" + " ".join("%-22s" % ("SL " + ("off" if not s else "%g" % s)) for s in sls))
        for H in holds:
            row = []
            for s in sls:
                c = next((c for c in cells if c["H"] == H and c["sl"] == s and not c["tp"] and not c["tr"]), None)
                row.append("%-22s" % ("%+5.1f (%+5.1f/%+5.1f)" % (c["mean"], c["h1"], c["h2"]) if c else "-"))
            print("   %6d " % H + " ".join(row))
        print("   -- hold x TP (SL %g, trail off): mean%% (h1/h2) --" % a.ref_sl)
        print("   %6s " % "hold" + " ".join("%-22s" % ("TP " + ("off" if not t else "%g" % t)) for t in tps))
        for H in holds:
            row = []
            for t in tps:
                c = next((c for c in cells if c["H"] == H and c["sl"] == a.ref_sl and c["tp"] == t and not c["tr"]),
                         None)
                row.append("%-22s" % ("%+5.1f (%+5.1f/%+5.1f)" % (c["mean"], c["h1"], c["h2"]) if c else "-"))
            print("   %6d " % H + " ".join(row))
        npass = sum(1 for c in cells if c["worse"] > 0)
        print("   %d of %d cells positive in both halves. With n ~%d a pick is only robust if its NEIGHBOURS "
              "(next hold / SL / TP) also pass.\n" % (npass, len(cells), len(sel)))


def _exit_walk(path, S, hold, sl, trail, sl_delay, tp=0.0):
    """exit_rule returning (index of the read that trips, kind) or (index of the last read <= hold, 'hold')."""
    peak, last = None, None
    for i, (t, v) in enumerate(path):
        if t > hold:
            break
        last = i
        if sl and t >= sl_delay and v <= S * (1 - sl / 100.0):
            return i, "sl"
        if tp and v >= S * (1 + tp / 100.0):
            return i, "tp"
        if trail and peak is not None and peak > S and v <= peak * (1 - trail / 100.0):
            return i, "trail"
        peak = v if peak is None else max(peak, v)
    return last, "hold"


def cmd_trails(a) -> None:
    """12-21 Jerome: 'the trail replay is the leading candidate and since we have no live justification for 10%, if
    there's a better backtested number we go with that' (live trail 10 cut FCjH at +2% / 4VNF at +6.9%, both ~+31-35%
    at +30 s). The live COMPLETE ride set at --caps (no-big, rts <= --rts), hold --hold, SL --sl from --sl-delay s,
    TP off, trailing width swept over --trail-list; costs = pool fee + --fixed. Two fills: AT the read that trips
    (as exits) and at the NEXT read (live sells after the read). Second block with the top-10 holder gate."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    tp_mode = bool(a.tp_list)   # 12-21 Jerome: does a TP on top of the chosen trail (a.trail) cut mean / total?
    widths = [float(x) for x in (a.tp_list if tp_mode else a.trail_list).split(",")]
    sweep = "TP" if tp_mode else "trail"
    H = a.hold
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    print("TRAILS: COMPLETE ride, no-big class, round_trip_share <= %.2f, hold %d s, SL %s from +%g s, %s, pool fee "
          "%g bps, fixed %.4f SOL. %d pools over %.1f d; half = before / after %s UTC." % (
              a.rts, H, "off" if not a.sl else "%g" % a.sl, a.sl_delay,
              ("trail %s, TP swept" % ("off" if not a.trail else "%g" % a.trail)) if tp_mode else "TP off, trail swept",
              a.fee_bps, a.fixed, len(raw), days,
              time.strftime("%m-%d %H:%M", time.gmtime(mid_bt))))
    print("  Reads = opening reserves + the pool's first ~100 txs + marks. 'at read' fills at the read that trips "
          "(optimistic in a fast drop); 'next read' fills at the read after it (closer to live, which sells after "
          "seeing the read). 'cut' = %s exits where the same rule without the %s paid more.\n" % (sweep, sweep))
    gates = [0.0] + ([a.top10_also] if a.top10_also > 0 else [])
    for cap in [float(x) for x in a.caps.split(",")]:
        for g in gates:
            sel = []
            for p in raw:
                if not (p.get("marks") or {}).get(str(H)):
                    continue
                w = window_rows(p, cap, a)
                if w is None or w[1][1]["big_c"] >= a.big_sol:
                    continue
                r = w[0].get("round_trip_share")
                if r is None or r > a.rts:
                    continue
                if g > 0 and w[0].get("top10") is not None and w[0]["top10"] >= g:
                    continue
                S = w[1][0]
                path = ride_path(p, S, a.fee_bps)
                if path:
                    sel.append((p, S, path))
            n1 = sum(1 for p, _S, _x in sel if p["mig_bt"] < mid_bt)
            print("== CAP %.1f SOL%s: n %d (h1 %d / h2 %d, %.1f/day)" % (
                cap, ", top10 < %g" % g if g else ", no top10 gate", len(sel), n1, len(sel) - n1, len(sel) / days))
            if len(sel) < 5:
                print("   too few trades\n")
                continue
            print("   %-6s | %-58s | %-30s | exits sl/tp/trail/hold  cut  SOL total" % (
                sweep, "fill AT read: mean  med   win   SOL/tr   h1 / h2", "fill NEXT read: mean  h1 / h2"))
            rows = []
            for tr in widths:
                pct, nxt, sol, h1, h2, n1x, n2x, kinds, cut = [], [], [], [], [], [], [], {}, 0
                tp_v, tr_v = (tr, a.trail) if tp_mode else (0.0, tr)
                for p, S, path in sel:
                    i, kind = _exit_walk(path, S, H, a.sl, tr_v, a.sl_delay, tp_v)
                    if i is None:
                        continue
                    v = path[i][1]
                    vn = path[i + 1][1] if kind != "hold" and i + 1 < len(path) else v
                    pc, pn = (v - S - a.fixed) / S * 100, (vn - S - a.fixed) / S * 100
                    early = p["mig_bt"] < mid_bt
                    pct.append(pc)
                    nxt.append(pn)
                    sol.append(v - S - a.fixed)
                    (h1 if early else h2).append(pc)
                    (n1x if early else n2x).append(pn)
                    kinds[kind] = kinds.get(kind, 0) + 1
                    if kind == ("tp" if tp_mode else "trail"):
                        j, _k = (_exit_walk(path, S, H, a.sl, tr_v, a.sl_delay, 0) if tp_mode
                                 else _exit_walk(path, S, H, a.sl, 0, a.sl_delay))
                        cut += j is not None and path[j][1] > v
                if not h1 or not h2:
                    continue
                m1, m2 = statistics.mean(h1), statistics.mean(h2)
                c = {"tr": tr, "mean": statistics.mean(pct), "med": statistics.median(pct),
                     "win": 100 * sum(1 for x in pct if x > 0) / len(pct), "sol": statistics.mean(sol), "h1": m1,
                     "h2": m2, "nmean": statistics.mean(nxt), "n1": statistics.mean(n1x), "n2": statistics.mean(n2x),
                     "tot": sum(sol)}
                rows.append(c)
                print("   %-6s | %+6.1f%% %+6.1f%% %3.0f%% %+.4f  %+6.1f / %+6.1f %s | %+6.1f%%  %+6.1f / %+6.1f %s"
                      " | %3d / %3d / %3d / %3d  %3d  %+.3f" % (
                          "off" if not tr else "%g" % tr, c["mean"], c["med"], c["win"], c["sol"], m1, m2,
                          "PASS" if min(m1, m2) > 0 else "    ", c["nmean"], c["n1"], c["n2"],
                          "PASS" if min(c["n1"], c["n2"]) > 0 else "    ", kinds.get("sl", 0), kinds.get("tp", 0),
                          kinds.get("trail", 0), kinds.get("hold", 0), cut, c["tot"]))
            ok = [c for c in rows if min(c["h1"], c["h2"]) > 0 and min(c["n1"], c["n2"]) > 0]
            if ok:
                b = max(ok, key=lambda c: min(c["n1"], c["n2"]))
                print("   best by worse half (next-read fill, both fills positive both halves): " + sweep + " %s (mean %+.1f%%,"
                      " next read %+.1f%%, h1 %+.1f / h2 %+.1f)" % ("off" if not b["tr"] else "%g" % b["tr"],
                                                                     b["mean"], b["nmean"], b["n1"], b["n2"]))
            else:
                print("   no width positive in both halves under both fills")
            print()


FILT_EXTRA = ["act10", "act25", "act100", "jump_sol", "jump_from", "gap_prev_s", "win_s", "rem_sol"]


def _ride_one(p, cap, a, g10, feats=True, rts_gate=True):
    """One live ride trade at `cap`: (S, net SOL at the next-read fill, features) or None. Gates = live: marks at the
    hold, no-big, rts <= a.rts, top10 < g10 (None kept). Exit = hold / SL from sl_delay / trail / TP via _exit_walk."""
    if not (p.get("marks") or {}).get(str(a.hold)):
        return None
    w = window_rows(p, cap, a)
    if w is None or w[1][1]["big_c"] >= a.big_sol:
        return None
    r = w[0].get("round_trip_share")
    if rts_gate and (r is None or r > a.rts):
        return None
    if g10 > 0 and w[0].get("top10") is not None and w[0]["top10"] >= g10:
        return None
    S = w[1][0]
    path = ride_path(p, S, a.fee_bps)
    if not path:
        return None
    i, kind = _exit_walk(path, S, a.hold, a.sl, a.trail, a.sl_delay, a.tp)
    if i is None:
        return None
    v = path[i][1]
    if a.fill == "next" and kind != "hold" and i + 1 < len(path):
        v = path[i + 1][1]
    f = {"round_trip_share": r}
    if feats:
        f = dict(w[0])
        rf = rug_feats(p, cap, a.watch) or {}
        for k in FILT_EXTRA:
            if k in rf:
                f[k] = rf[k]
        f["rem_sol"] = S / (1 + a.fee_bps / 1e4)
        if getattr(a, "clust", False):
            f.update(cluster_feats(p, cap))
    return S, v - S - a.fixed, f


CLUST_KEYS = ["cl_slot_n", "cl_slot_n_xl", "cl_slot_share", "cl_slot_share_xl", "cl_size_n", "cl_size_share",
              "cl_sol_n", "cl_mid_n", "cl_mid_share", "xfer_n", "xfer_sold_share", "xfer_sold_sol", "neg_top_n"]


def cluster_feats(p: dict, cap: float, top: int = 60, tol: float = 0.03) -> dict:
    """12-21 Jerome after 6vSin (about 19 top-60 curve holders, 0.25-0.54% of supply each, all sold in one slot 5 s
    after the migration) and 7Fbis (19.2 of the 24.8 SOL dumped came from wallets with NO curve buy): wallet-cluster
    and transfer signs at the ride entry, from the curve trades only (free). Top-`top` holders by net curve tokens.
    cl_slot_n = most top holders whose FIRST curve buy sits in one slot (_xl = launch slot left out), cl_slot_share =
    supply held by top holders sharing a first-buy slot with another top holder; cl_size_n / _share = biggest group
    of top holders with bags within `tol` of each other; cl_sol_n = most top holders whose first buy was the same SOL
    (0.001); cl_mid_n / _share = top holders holding 0.2-1% each; xfer_* = wallets that SOLD more curve tokens than
    they bought (tokens came by transfer) and what they sold; neg_top_n = such wallets that sold >= 0.2% of supply.
    Holders that got tokens by transfer and never traded the curve are invisible here (needs chain reads)."""
    tr = p["trades"]
    out = {k: None for k in CLUST_KEYS}
    if not tr or not p.get("reached_start"):
        return out
    cut = next((i for i, r in enumerate(tr) if REAL_END - real_sol_from_ata(r[5]) <= cap), None)
    if cut is None:
        return out
    reach = REAL_END - real_sol_from_ata(tr[cut][5]) > 0.005
    pre = tr[:cut + 1] if reach else tr[:cut]
    if not pre:
        return out
    hold, first, bought, sold_tok, sold_sol = {}, {}, {}, {}, {}
    for r in pre:
        w = r[2]
        hold[w] = hold.get(w, 0.0) + r[4]
        if r[3] > 0:
            bought[w] = bought.get(w, 0.0) + r[4]
            if w not in first:
                first[w] = (r[1], round(r[3], 3))
        elif r[3] < 0:
            sold_tok[w] = sold_tok.get(w, 0.0) - r[4]
            sold_sol[w] = sold_sol.get(w, 0.0) - r[3]
    s0 = pre[0][1]
    tops = sorted(((v, w) for w, v in hold.items() if v > 1.0), reverse=True)[:top]
    by_slot, by_sol = {}, {}
    for v, w in tops:
        if w in first:
            by_slot.setdefault(first[w][0], []).append(v)
            by_sol.setdefault(first[w][1], []).append(v)
    grp = list(by_slot.items())
    out["cl_slot_n"] = max((len(g) for _, g in grp), default=0)
    out["cl_slot_n_xl"] = max((len(g) for sl, g in grp if sl != s0), default=0)
    out["cl_slot_share"] = sum(sum(g) for _, g in grp if len(g) >= 2) / SUPPLY
    out["cl_slot_share_xl"] = sum(sum(g) for sl, g in grp if len(g) >= 2 and sl != s0) / SUPPLY
    out["cl_sol_n"] = max((len(g) for sol, g in by_sol.items() if sol > 0), default=0)
    vs = sorted(v for v, _ in tops)
    best_n, best_s, j = 0, 0.0, 0
    for i in range(len(vs)):
        while vs[i] > vs[j] * (1 + tol):
            j += 1
        n = i - j + 1
        if n > best_n:
            best_n, best_s = n, sum(vs[j:i + 1])
    out["cl_size_n"] = best_n
    out["cl_size_share"] = best_s / SUPPLY
    mid = [v for v, _ in tops if 0.002 * SUPPLY <= v <= 0.01 * SUPPLY]
    out["cl_mid_n"] = len(mid)
    out["cl_mid_share"] = sum(mid) / SUPPLY
    xf = [w for w, t in sold_tok.items() if t > bought.get(w, 0.0) + 1.0]
    out["xfer_n"] = len(xf)
    out["xfer_sold_share"] = sum(sold_tok[w] - bought.get(w, 0.0) for w in xf) / SUPPLY
    out["xfer_sold_sol"] = sum(sold_sol[w] for w in xf)
    out["neg_top_n"] = sum(1 for w in xf if sold_tok[w] - bought.get(w, 0.0) >= 0.002 * SUPPLY)
    return out


def _filt_rules(rows, keys, qs=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9)):
    """Skip rules 'f <= c' (low tail) and 'f >= c' (high tail), cuts at the quantiles of `rows`."""
    out = []
    for k in keys:
        xs = sorted(r[3][k] for r in rows if isinstance(r[3].get(k), (int, float)))
        if len(xs) < 10 or xs[0] == xs[-1]:
            continue
        seen = set()
        for q in qs:
            c = xs[min(int(q * len(xs)), len(xs) - 1)]
            for side in ("<=", ">="):
                if (side, c) in seen:
                    continue
                seen.add((side, c))
                out.append((k, side, c))
    return out


def _skip(f, rule):
    k, side, c = rule
    x = f.get(k)
    if not isinstance(x, (int, float)):
        return False                          # missing = kept (as the live top10 gate)
    return x <= c if side == "<=" else x >= c


def cmd_clusters(a) -> None:
    """12-21 Jerome ('do the study first', 'both of them'): wallet-cluster and transfer-holder skip gates on the live
    ride set. Prints how the cluster / transfer features sit in winners vs losers and on the check mints, then runs
    the `filters` machinery on these features only (in-sample both-halves list, pick on one half scored on the other,
    shuffled-outcome control); bar = total SOL. Size-up block off."""
    a.clust = True
    a.filt_keys = CLUST_KEYS
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    cap = float(a.caps.split(",")[0])
    rows = []
    for p in raw:
        r = _ride_one(p, cap, a, a.max_top10)
        if r is not None:
            rows.append((p, r[0], r[1], r[2]))
    print("CLUSTERS: %d ride trades at cap %.1f from %d pools (features from curve trades only; holders that got "
          "tokens by transfer and never traded the curve are NOT seen)" % (len(rows), cap, len(raw)))
    if rows:
        win = [r for r in rows if r[2] > 0]
        los = [r for r in rows if r[2] <= 0]
        big = [r for r in rows if r[2] / r[1] <= -0.25]
        print("   %-18s %10s %10s %10s %10s" % ("feature (median)", "all", "winners", "losers", "loss<=-25%"))
        for k in CLUST_KEYS:
            def md(rr):
                xs = [r[3][k] for r in rr if isinstance(r[3].get(k), (int, float))]
                return "%10.4g" % statistics.median(xs) if xs else "       n/a"
            print("   %-18s %s %s %s %s" % (k, md(rows), md(win), md(los), md(big)))
        print("   n: all %d, winners %d, losers %d, loss <= -25%% %d" % (len(rows), len(win), len(los), len(big)))
    chk = [m.strip() for m in (a.check_mints or "").split(",") if m.strip()]
    for m in chk:
        hit = [p for p in raw if (p.get("mint") or "").startswith(m)]
        if not hit:
            print("   check %s: not in the study data (live trade after the fetch window)" % m)
            continue
        p = hit[0]
        cf = cluster_feats(p, cap)
        r = _ride_one(p, cap, a, a.max_top10)
        print("   check %s: %s | %s" % (m, "ride net %+.3f SOL" % r[1] if r else "not in the ride set",
                                         ", ".join("%s %.4g" % (k, v) for k, v in cf.items() if v is not None)))
    a.size_caps = ""
    cmd_filters(a)


def cmd_rtssweep(a) -> None:
    """12-21 Jerome: 'Top 10 holders <50% I'm confident with, but I don't think we've retested the rts numbers with
    Top 10 included? There are a few RTS 0.3-0.4 that we've missed on our filter.' Live ride set per cap (no-big,
    top10 < --max-top10 with None kept, live exit, next-read fill) with NO rts gate, then: rts <= X for every X in
    --rts-list (1 = off, rts unknown still skipped as live), each rts band in --bands on its own, and rts unknown."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    evs = {r["pool"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)}
    scale = max(len(evs) / len(raw), 1.0) if evs else 1.0
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    g10 = a.max_top10
    xs = [float(x) for x in a.rts_list.split(",") if x.strip()]
    bands = []
    for b in a.bands.split(","):
        if "-" in b:
            lo, hi = b.split("-")
            bands.append((float(lo), float(hi)))
    print("RTS SWEEP: no-big, top10 < %s (unknown kept), hold %d s, SL %s from +%g s, trail %s, TP %s, fill at the %s "
          "read, pool fee %g bps, fixed %.4f SOL. %d pools over %.1f d (x%.2f to live); half = before / after %s UTC." % (
              g10 or "off", a.hold, a.sl or "off", a.sl_delay, a.trail or "off", a.tp or "off",
              "NEXT" if a.fill == "next" else "tripping", a.fee_bps, a.fixed, len(raw), days, scale,
              time.strftime("%m-%d %H:%M", time.gmtime(mid_bt))))
    pc = lambda rr: [r[1] / r[0] * 100 for r in rr]

    def summ(rr, label):
        if not rr:
            return "   %-22s n   0" % label
        h = [[r for r in rr if r[3] == k] for k in (0, 1)]
        m = lambda q: "%+6.1f%%" % statistics.mean(pc(q)) if q else "    n/a"
        return ("   %-22s n %3d (%5.1f/d live)  mean %+6.1f%%  med %+6.1f%%  win %3.0f%%  SOL/tr %+.3f  SOL %+7.3f "
                "(%+.2f/d live)  h1 %s SOL %+.3f | h2 %s SOL %+.3f" % (
                    label, len(rr), len(rr) / days * scale, statistics.mean(pc(rr)), statistics.median(pc(rr)),
                    100 * sum(1 for x in pc(rr) if x > 0) / len(rr), sum(r[1] for r in rr) / len(rr),
                    sum(r[1] for r in rr), sum(r[1] for r in rr) / days * scale, m(h[0]), sum(r[1] for r in h[0]),
                    m(h[1]), sum(r[1] for r in h[1])))
    for cap in [float(c) for c in a.caps.split(",") if c.strip()]:
        rows = []
        for p in raw:
            r = _ride_one(p, cap, a, g10, feats=False, rts_gate=False)
            if r is not None:
                rows.append((r[0], r[1], r[2].get("round_trip_share"), int(p["mig_bt"] >= mid_bt)))
        known = [r for r in rows if r[2] is not None]
        print("\n== cap %.1f SOL: %d trades before the rts gate (%d rts known, %d unknown)" % (
            cap, len(rows), len(known), len(rows) - len(known)))
        print("  rts <= X (unknown skipped, as live):")
        for x in xs:
            print(summ([r for r in known if r[2] <= x], "off" if x >= 1 else "rts <= %.2f" % x))
        print("  bands on their own:")
        for lo, hi in bands:
            print(summ([r for r in known if lo < r[2] <= hi], "%.2f < rts <= %.2f" % (lo, hi)))
        print(summ([r for r in rows if r[2] is None], "rts unknown"))
        if known and a.rts_dump:
            print("  trades with %.2f < rts <= %.2f (rts, rem SOL, net %%, half):" % (a.rts, a.rts_dump))
            for r in sorted((r for r in known if a.rts < r[2] <= a.rts_dump), key=lambda r: r[2]):
                print("     %.3f  %5.2f  %+6.1f%%  h%d" % (r[2], r[0] / (1 + a.fee_bps / 1e4), r[1] / r[0] * 100, r[3] + 1))


def reach_class(p: dict, cap: float):
    """12-21 Jerome after DOGEMAS (4 buys at idx 185-188 took the curve from ~14 SOL left to complete in ONE slot, the
    migration next at idx 189): window_rows enters after the first trade with <= cap left, even when that state only
    existed INSIDE a slot that also completed the curve. A WS push shows the curve at the end of a slot, so such a
    state is never visible live. Returns (entry slot, completion slot, gap slots, completion in the migration slot,
    trades from entry to completion, SOL left at the end of the entry slot) or None."""
    tr = p["trades"]
    i = next((k for k, r in enumerate(tr) if REAL_END - real_sol_from_ata(r[5]) <= cap), None)
    if i is None:
        return None
    k = next((j for j in range(i, len(tr)) if REAL_END - real_sol_from_ata(tr[j][5]) <= 0.005), None)
    s_e = tr[i][1]
    s_c = tr[k][1] if k is not None else p.get("mig_slot")
    if s_c is None:
        return None
    last = max(j for j in range(i, len(tr)) if tr[j][1] == s_e)
    end_left = REAL_END - real_sol_from_ata(tr[last][5])
    return s_e, s_c, s_c - s_e, s_c == p.get("mig_slot"), (k - i if k is not None else None), end_left


def cmd_reach(a) -> None:
    """12-21 Jerome: 'so is this a pool that the study counts as a winner? If so, our winner numbers could be
    inflated.' Live ride set per cap (no-big, rts <= --rts, top10 < --max-top10, live exit, next-read fill) split by
    how far the entry state sat from the completing trade: SAME SLOT (only visible inside the slot = unreachable from
    a WS push), and of those the ones whose completion shares the migration slot (bundle-like); gap 1 slot; 2-5;
    > 5. Then the base stats with the same-slot trades left out. Always runs on the OLD entry (it is the check of it)."""
    a.same_slot = True
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    evs = {r["pool"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)}
    scale = max(len(evs) / len(raw), 1.0) if evs else 1.0
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    g10 = a.max_top10
    print("REACH: live ride set, no-big, rts <= %.2f, top10 < %s, hold %d s, SL %s from +%g s, trail %s, TP %s, fill at "
          "the %s read, pool fee %g bps, fixed %.4f SOL. %d pools over %.1f d (x%.2f to live); half = before / after "
          "%s UTC." % (a.rts, g10 or "off", a.hold, a.sl or "off", a.sl_delay, a.trail or "off", a.tp or "off",
                       "NEXT" if a.fill == "next" else "tripping", a.fee_bps, a.fixed, len(raw), days, scale,
                       time.strftime("%m-%d %H:%M", time.gmtime(mid_bt))))
    print("  gap = completion slot - slot of the first trade that left <= cap. gap 0 = that state only existed inside "
          "the completing slot: a WS push (end of slot) never shows it.")
    pc = lambda rr: [r[1] / r[0] * 100 for r in rr]

    def summ(rr, label):
        if not rr:
            return "   %-26s n   0" % label
        h = [[r for r in rr if r[2] == k] for k in (0, 1)]
        m = lambda q: "%+6.1f%%" % statistics.mean(pc(q)) if q else "    n/a"
        return ("   %-26s n %3d (%5.1f/d live)  mean %+6.1f%%  med %+6.1f%%  win %3.0f%%  SOL/tr %+.3f  SOL %+7.3f "
                "(%+.2f/d live)  h1 %s SOL %+.3f | h2 %s SOL %+.3f" % (
                    label, len(rr), len(rr) / days * scale, statistics.mean(pc(rr)), statistics.median(pc(rr)),
                    100 * sum(1 for x in pc(rr) if x > 0) / len(rr), sum(r[1] for r in rr) / len(rr),
                    sum(r[1] for r in rr), sum(r[1] for r in rr) / days * scale, m(h[0]), sum(r[1] for r in h[0]),
                    m(h[1]), sum(r[1] for r in h[1])))
    for cap in [float(c) for c in a.caps.split(",") if c.strip()]:
        rows = []
        for p in raw:
            r = _ride_one(p, cap, a, g10, feats=False)
            if r is None:
                continue
            c = reach_class(p, cap)
            if c is None:
                continue
            rows.append((r[0], r[1], int(p["mig_bt"] >= mid_bt), c, p))
        print("\n== cap %.1f SOL: %d trades" % (cap, len(rows)))
        same = [r for r in rows if r[3][2] <= 0]
        print(summ(rows, "ALL (study as run)"))
        print(summ(same, "gap 0 SAME SLOT (unreach.)"))
        print(summ([r for r in same if r[3][3]], "  of which comp in mig slot"))
        print(summ([r for r in same if not r[3][3]], "  of which mig later"))
        print(summ([r for r in rows if r[3][2] == 1], "gap 1 slot"))
        print(summ([r for r in rows if 2 <= r[3][2] <= 5], "gap 2-5 slots"))
        print(summ([r for r in rows if r[3][2] > 5], "gap > 5 slots"))
        print(summ([r for r in rows if r[3][3]], "comp in mig slot (any gap)"))
        keep = [r for r in rows if r[3][2] > 0]
        print(summ(keep, "REACHABLE (gap >= 1)"))
        print(summ([r for r in rows if r[3][2] > 1], "STRICT (gap >= 2)"))
        if rows and keep:
            d_mean = statistics.mean(pc(keep)) - statistics.mean(pc(rows))
            d_sol = sum(r[1] for r in keep) - sum(r[1] for r in rows)
            print("  same-slot left out: mean %+.1f pts, total SOL %+.3f (%+.2f/d live)" % (
                d_mean, d_sol, d_sol / days * scale))
        if same and a.reach_dump:
            print("  gap-0 trades (pool, entry slot, trades to completion, SOL left at end of entry slot, net %%, mig slot?):")
            for r in sorted(same, key=lambda r: -r[1]):
                c = r[3]
                print("     %s  %d  %s  %.3f  %+6.1f%%  %s" % (r[4]["pool"][:8], c[0], c[4], c[5],
                                                            r[1] / r[0] * 100, "mig" if c[3] else "-"))


def _retune_set(raw, cap, a, mid_bt):
    """Per cap, every ride candidate before the rts / top10 gates: (S, path, rts, top10, half). Marks at the hold +
    no-big as live. Entry = window_rows (reachable end-of-slot default; --same-slot = old)."""
    out = []
    for p in raw:
        if not (p.get("marks") or {}).get(str(a.hold)):
            continue
        w = window_rows(p, cap, a)
        if w is None or w[1][1]["big_c"] >= a.big_sol:
            continue
        S = w[1][0]
        path = ride_path(p, S, a.fee_bps)
        if path:
            out.append((S, path, w[0].get("round_trip_share"), w[0].get("top10"), int(p["mig_bt"] >= mid_bt)))
    return out


def _retune_nets(cands, a, rts=None, top10=None, sl=None, trail=None, tp=None):
    """(S, net SOL at the next-read fill, half) for the candidates passing rts (unknown skipped) / top10 (None kept)."""
    rts = a.rts if rts is None else rts
    top10 = a.max_top10 if top10 is None else top10
    sl = a.sl if sl is None else sl
    trail = a.trail if trail is None else trail
    tp = a.tp if tp is None else tp
    rows = []
    for S, path, r, t10, h in cands:
        if rts < 1 and (r is None or r > rts):
            continue
        if top10 > 0 and t10 is not None and t10 >= top10:
            continue
        i, kind = _exit_walk(path, S, a.hold, sl, trail, a.sl_delay, tp)
        if i is None:
            continue
        v = path[i][1]
        if a.fill == "next" and kind != "hold" and i + 1 < len(path):
            v = path[i + 1][1]
        rows.append((S, v - S - a.fixed, h))
    return rows


def cmd_retune(a) -> None:
    """12-21 Jerome approved reachable-only entries as the study default ('great idea' after reach1: 70 of 152 cap-6
    rides entered on a state that only existed inside the completing slot). One run, one file: the live settings
    re-checked on the reachable entry at each --caps: baseline (reachable vs the old same-slot entry), trail sweep
    (TP off), TP sweep at --trail, SL sweep, rts sweep (unknown skipped), top10 sweep, cap sweep (--cap-list). Each
    sweep varies one knob, the rest stay at the live values given on the command line. Next-read fill by default."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    evs = {r["pool"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)}
    scale = max(len(evs) / len(raw), 1.0) if evs else 1.0
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    print("RETUNE (reachable entry = end of the slot that first left <= cap; slots that completed the curve skipped). "
          "Live: rts <= %.2f (unknown skipped), top10 < %s (unknown kept), hold %d s, SL %s from +%g s, trail %s, TP %s, "
          "fill at the %s read, pool fee %g bps, fixed %.4f SOL. %d pools over %.1f d (x%.2f to live); half = before / "
          "after %s UTC." % (a.rts, a.max_top10 or "off", a.hold, a.sl or "off", a.sl_delay, a.trail or "off",
                             a.tp or "off", "NEXT" if a.fill == "next" else "tripping", a.fee_bps, a.fixed, len(raw),
                             days, scale, time.strftime("%m-%d %H:%M", time.gmtime(mid_bt))))
    print("  Each block varies ONE setting; '*' = best by the worse half's SOL (both halves must be > 0).")
    pc = lambda rr: [r[1] / r[0] * 100 for r in rr]

    def summ(rr, label):
        if not rr:
            return "   %-18s n   0" % label, None
        h = [[r for r in rr if r[2] == k] for k in (0, 1)]
        m = lambda q: "%+6.1f%%" % statistics.mean(pc(q)) if q else "    n/a"
        hs = [sum(r[1] for r in q) for q in h]
        return ("   %-18s n %3d (%5.1f/d live)  mean %+6.1f%%  med %+6.1f%%  win %3.0f%%  SOL/tr %+.3f  SOL %+7.3f "
                "(%+6.2f/d live)  h1 %s SOL %+.3f | h2 %s SOL %+.3f" % (
                    label, len(rr), len(rr) / days * scale, statistics.mean(pc(rr)), statistics.median(pc(rr)),
                    100 * sum(1 for x in pc(rr) if x > 0) / len(rr), sum(r[1] for r in rr) / len(rr),
                    sum(r[1] for r in rr), sum(r[1] for r in rr) / days * scale, m(h[0]), hs[0], m(h[1]), hs[1]),
                min(hs) if h[0] and h[1] else None)

    def block(title, items):
        print("  " + title)
        lines = [summ(rr, lab) for lab, rr in items]
        ok = [(i, k) for i, (_l, k) in enumerate(lines) if k is not None and k > 0]
        best = max(ok, key=lambda x: x[1])[0] if ok else None
        for i, (l, _k) in enumerate(lines):
            print(l + ("  *" if i == best else ""))

    lab = lambda x: "off" if not x else "%g" % x
    flist = lambda s: [float(x) for x in s.split(",") if x.strip()]
    same0 = getattr(a, "same_slot", False)
    for cap in flist(a.caps):
        cands = _retune_set(raw, cap, a, mid_bt)
        a.same_slot = True
        old = _retune_set(raw, cap, a, mid_bt)
        a.same_slot = same0
        print("\n== CAP %.1f SOL: %d reachable candidates before the rts / top10 gates (old same-slot entry: %d)" % (
            cap, len(cands), len(old)))
        block("baseline at the live settings:", [("REACHABLE (new)", _retune_nets(cands, a)),
                                                  ("old same-slot", _retune_nets(old, a))])
        block("trail sweep (TP off):", [("trail " + lab(x), _retune_nets(cands, a, trail=x, tp=0.0))
                                        for x in flist(a.trail_list)])
        block("TP sweep at trail %s:" % lab(a.trail), [("TP " + lab(x), _retune_nets(cands, a, tp=x))
                                                       for x in flist(a.tp_list or "0,15,20,25,30,40,50")])
        block("SL sweep (from +%g s):" % a.sl_delay, [("SL " + lab(x), _retune_nets(cands, a, sl=x))
                                                      for x in flist(a.sls)])
        block("rts sweep (unknown skipped; 1 = off):", [("rts <= " + ("off" if x >= 1 else "%.2f" % x),
                                                         _retune_nets(cands, a, rts=x)) for x in flist(a.rts_list)])
        block("top10 sweep (0 = off):", [("top10 < " + lab(x), _retune_nets(cands, a, top10=x))
                                         for x in flist(a.top10_list)])
    if a.cap_list:
        print("\n== CAP SWEEP at the live settings (reachable entry):")
        block("cap:", [("cap %g" % c, _retune_nets(_retune_set(raw, c, a, mid_bt), a)) for c in flist(a.cap_list)])


def cmd_top1(a) -> None:
    """12-23 Jerome (a coin with top1 49% / top10 50% sat just under the live top10 < 0.5 cut): 'check the backtest
    and live trades for a top1 rule'. Live ride set per --caps (reachable entry, no-big, rts <= --rts with unknown
    skipped, top10 < --max-top10 with unknown kept), live exit (--hold / --sl from +--sl-delay / --trail / --tp,
    next-read fill). top1 = largest single wallet's net curve tokens / 1e9 supply at entry, the same definition as
    grad_rts.holders_of (curve trades only, creator INCLUDED, transfers invisible, the curve itself is not a trader).
    Blocks: (1) skip top1 >= X for X in --top1-list: kept / skipped stats + shuffled-top1 control; (2) top10 sweep on
    the same exits (top1 off); (3) the corner top1 >= --corner with top10 < the cut, every trade listed."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    evs = {r["pool"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)}
    scale = max(len(evs) / len(raw), 1.0) if evs else 1.0
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    flist = lambda s: [float(x) for x in s.split(",") if x.strip()]
    print("TOP1 RULE (reachable entry). Base gates as live: no-big, rts <= %.2f (unknown skipped), top10 < %s (unknown "
          "kept). Exit hold %d s, SL %s from +%g s, trail %s, TP %s, fill at the %s read, pool fee %g bps, fixed %.4f "
          "SOL. %d pools over %.1f d (x%.2f to live); half = before / after %s UTC." % (
              a.rts, a.max_top10 or "off", a.hold, a.sl or "off", a.sl_delay, a.trail or "off", a.tp or "off",
              "NEXT" if a.fill == "next" else "tripping", a.fee_bps, a.fixed, len(raw), days, scale,
              time.strftime("%m-%d %H:%M", time.gmtime(mid_bt))))
    print("  top1 / top10 = net curve tokens per wallet at entry (creator included, transfers not seen) = the sniper's "
          "grad_rts figure; the dashboard's top holder % is token ACCOUNTS (getTokenLargestAccounts minus the curve's "
          "own account), so transfers show there and not here.")
    pc = lambda rr: [r[1] / r[0] * 100 for r in rr]

    def line(rr, label):
        if not rr:
            return "   %-20s n   0" % label
        h = [[r for r in rr if r[2] == k] for k in (0, 1)]
        m = lambda q: "%+6.1f%%" % statistics.mean(pc(q)) if q else "    n/a"
        x = pc(rr)
        return ("   %-20s n %3d (%5.1f/d live)  mean %+6.1f%%  med %+6.1f%%  win %3.0f%%  SOL %+7.3f (%+6.2f/d live)  "
                "h1 %s SOL %+.3f | h2 %s SOL %+.3f  worst %+6.1f%%" % (
                    label, len(rr), len(rr) / days * scale, statistics.mean(x), statistics.median(x),
                    100 * sum(1 for v in x if v > 0) / len(rr), sum(r[1] for r in rr), sum(r[1] for r in rr) / days * scale,
                    m(h[0]), sum(r[1] for r in h[0]), m(h[1]), sum(r[1] for r in h[1]), min(x)))

    def net(S, path):
        i, kind = _exit_walk(path, S, a.hold, a.sl, a.trail, a.sl_delay, a.tp)
        if i is None:
            return None
        v = path[i][1]
        if a.fill == "next" and kind != "hold" and i + 1 < len(path):
            v = path[i + 1][1]
        return v - S - a.fixed, kind

    rng = random.Random(a.seed)
    cuts = flist(a.top1_list)
    for cap in flist(a.caps):
        cands = []
        for p in raw:
            if not (p.get("marks") or {}).get(str(a.hold)):
                continue
            w = window_rows(p, cap, a)
            if w is None or w[1][1]["big_c"] >= a.big_sol:
                continue
            S = w[1][0]
            path = ride_path(p, S, a.fee_bps)
            if not path:
                continue
            o = net(S, path)
            if o is None:
                continue
            f = w[0]
            cands.append({"S": S, "net": o[0], "kind": o[1], "h": int(p["mig_bt"] >= mid_bt), "rts": f.get("round_trip_share"),
                          "top10": f.get("top10"), "top1": f.get("top1"), "bt": p["mig_bt"],
                          "mint": p.get("mint") or "", "pool": p.get("pool") or ""})
        rts_ok = [c for c in cands if c["rts"] is not None and c["rts"] <= a.rts]
        base = [c for c in rts_ok if not (a.max_top10 > 0 and c["top10"] is not None and c["top10"] >= a.max_top10)]
        tup = lambda cc: [(c["S"], c["net"], c["h"]) for c in cc]
        print("\n== CAP %.1f SOL: %d candidates, %d pass rts, %d pass top10 too (base set; top1 unknown %d)" % (
            cap, len(cands), len(rts_ok), len(base), sum(1 for c in base if c["top1"] is None)))
        t1 = sorted(c["top1"] for c in base if c["top1"] is not None)
        if t1:
            q = lambda f_: t1[min(len(t1) - 1, int(f_ * len(t1)))]
            print("  top1 in the base set: p10 %.3f  p25 %.3f  med %.3f  p75 %.3f  p90 %.3f  max %.3f; >= 0.10: %d, >= 0.20: "
                  "%d, >= 0.30: %d" % (q(0.1), q(0.25), q(0.5), q(0.75), q(0.9), t1[-1], sum(1 for v in t1 if v >= 0.1),
                                       sum(1 for v in t1 if v >= 0.2), sum(1 for v in t1 if v >= 0.3)))
        print(line(tup(base), "BASE (no top1 rule)"))
        print("  skip top1 >= X (unknown kept). Each X: KEPT line, then the SKIPPED group on its own; dSOL = kept SOL - "
              "base SOL; p = share of %d shuffles (top1 values shuffled across the base set) where the same X gains "
              ">= dSOL." % a.shuffles_t1)
        base_sol = sum(c["net"] for c in base)
        vals = [c["top1"] for c in base]
        nets = [c["net"] for c in base]
        sh = []
        for _ in range(a.shuffles_t1):
            v = vals[:]
            rng.shuffle(v)
            sh.append(v)
        gains_by_cut = {}
        for X in cuts:
            kept = [c for c in base if c["top1"] is None or c["top1"] < X]
            skip = [c for c in base if c["top1"] is not None and c["top1"] >= X]
            d = sum(c["net"] for c in kept) - base_sol
            sim_d = []
            for v in sh:
                sim_d.append(sum(n for n, t in zip(nets, v) if t is None or t < X) - base_sol)
            gains_by_cut[X] = (d, sim_d)
            p = sum(1 for z in sim_d if z >= d - 1e-12) / len(sim_d) if sim_d and skip else float("nan")
            print(line(tup(kept), "top1 < %.2f KEPT" % X) + "  dSOL %+.3f  p %.2f" % (d, p))
            print(line(tup(skip), "   skipped >= %.2f" % X))
        if gains_by_cut and a.shuffles_t1:
            obs = max(d for d, _s in gains_by_cut.values())
            simmax = [max(gains_by_cut[X][1][k] for X in cuts) for k in range(a.shuffles_t1)]
            pm = sum(1 for z in simmax if z >= obs - 1e-12) / len(simmax)
            print("  BEST-OF-CUTS control: best dSOL %+.3f; shuffled top1 reaches that with its own best cut in %.0f%% of %d "
                  "runs (<= 5%% = more than luck)." % (obs, 100 * pm, len(simmax)))
        print("  top10 sweep on the same exits (rts gate on, top1 off, top10 unknown kept; 0 = off):")
        for X in flist(a.top10_list):
            kept = [c for c in rts_ok if not (X > 0 and c["top10"] is not None and c["top10"] >= X)]
            print(line(tup(kept), "top10 < %s" % ("off" if not X else "%.2f" % X)))
        corner = [c for c in base if c["top1"] is not None and c["top1"] >= a.corner]
        print("  CORNER top1 >= %.2f inside the base set (top10 < %s): %d trades" % (a.corner, a.max_top10 or "off", len(corner)))
        print(line(tup(corner), "corner"))
        for c in sorted(corner, key=lambda c: c["bt"]):
            print("     %s  %-10s top1 %.3f top10 %s rts %.3f rem %.2f  net %+6.1f%% (%s)  h%d" % (
                time.strftime("%m-%d %H:%M", time.gmtime(c["bt"])), c["mint"][:10], c["top1"],
                "%.3f" % c["top10"] if c["top10"] is not None else "?", c["rts"], c["S"] / (1 + a.fee_bps / 1e4),
                c["net"] / c["S"] * 100, c["kind"], c["h"] + 1))
        if a.top1_dump:
            print("  base set by top1 (highest %d): top1, top10, net %%, exit, half" % a.top1_dump)
            for c in sorted((c for c in base if c["top1"] is not None), key=lambda c: -c["top1"])[:a.top1_dump]:
                print("     %.3f  %s  %+6.1f%%  %-5s h%d  %s" % (c["top1"], "%.3f" % c["top10"] if c["top10"] is not None else "  ?  ",
                                                         c["net"] / c["S"] * 100, c["kind"], c["h"] + 1, c["mint"][:10]))


def cover_at(p: dict, cap: float):
    """12-23 (top1check: flagged live coins sum/sold ~0.46): curve_trade credits ONE trader per tx (the largest token
    delta), so a tx where several wallets buy (launch bundles: create + dev buy + other wallets) loses the others'
    tokens. Per pool at the ride entry (same cut as features): tokens the curve had sold (1e9 - curve account),
    tokens credited to traders, the unaccounted share, the number of txs that lost > 1% of supply, and top1 / top10
    with the unaccounted tokens counted as ONE extra holder. None if not reachable / history not complete."""
    tr = p.get("trades") or []
    if not tr or not p.get("reached_start"):
        return None
    cut = next((i for i, r in enumerate(tr) if REAL_END - real_sol_from_ata(r[5]) <= cap), None)
    if cut is None:
        return None
    reach = REAL_END - real_sol_from_ata(tr[cut][5]) > 0.005
    pre = tr[:cut + 1] if reach else tr[:cut]
    if not pre:
        return None
    sold = SUPPLY - pre[-1][5]
    cred = sum(r[4] for r in pre)
    lossy, prev, first_lossy = 0, SUPPLY, None
    for r in pre:
        d = prev - r[5]
        if abs(d) - abs(r[4]) > 0.01 * SUPPLY:
            lossy += 1
            if first_lossy is None:
                first_lossy = r[1] - pre[0][1]
        prev = r[5]
    hold = {}
    for r in pre:
        hold[r[2]] = hold.get(r[2], 0.0) + r[4]
    v = sorted((x for x in hold.values() if x > 1.0), reverse=True)
    miss = max(sold - cred, 0.0)
    va = sorted(v + ([miss] if miss > 1.0 else []), reverse=True)
    return {"sold": sold, "cov": cred / sold if sold > 0 else None, "miss": miss / SUPPLY, "lossy": lossy,
            "lossy_slot": first_lossy, "top1": v[0] / SUPPLY if v else 0.0, "top10": sum(v[:10]) / SUPPLY,
            "top1_adj": va[0] / SUPPLY if va else 0.0, "top10_adj": sum(va[:10]) / SUPPLY}


def cmd_cover(a) -> None:
    """12-23 (coordinator after top1check): does the backtest lose the same tokens as the live sniper (one trader per
    tx), how often, since when, and what would each guard cost on the ride set? Guards: A = top10 with the
    unaccounted tokens as one holder < --max-top10; B = skip when coverage < X (--cov-list). Free, saved pools.jsonl."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    flist = lambda s: [float(x) for x in s.split(",") if x.strip()]
    print("COVERAGE (tokens credited to a trader / tokens the curve had sold, at the ride entry). %d pools %s .. %s "
          "UTC; hold %d s, SL %s from +%g s, trail %s, next-read fill; rts <= %.2f, top10 < %s." % (
              len(raw), time.strftime("%m-%d", time.gmtime(raw[0]["mig_bt"])),
              time.strftime("%m-%d", time.gmtime(raw[-1]["mig_bt"])), a.hold, a.sl or "off", a.sl_delay,
              a.trail or "off", a.rts, a.max_top10 or "off"))
    allc = [c for c in (cover_at(p, 3.0) for p in raw) if c]
    if allc:
        cv = sorted(c["cov"] for c in allc if c["cov"] is not None)
        q = lambda f_: cv[min(len(cv) - 1, int(f_ * len(cv)))]
        print("  ALL pools with full history at 3 SOL left: n %d  coverage p05 %.3f p25 %.3f med %.3f; < 0.95 %d, < 0.9 "
              "%d, < 0.7 %d; pools with a tx losing > 1%% of supply %d" % (
                  len(cv), q(0.05), q(0.25), q(0.5), sum(1 for x in cv if x < 0.95), sum(1 for x in cv if x < 0.9),
                  sum(1 for x in cv if x < 0.7), sum(1 for c in allc if c["lossy"])))
        byday = {}
        for p in raw:
            c = cover_at(p, 3.0)
            if c:
                k = time.strftime("%m-%d", time.gmtime(p["mig_bt"]))
                byday.setdefault(k, []).append(c["cov"] < 0.9)
        print("  pools with coverage < 0.9 by day: " + "  ".join("%s %d/%d" % (k, sum(v), len(v)) for k, v in sorted(byday.items())))
    for cap in flist(a.caps):
        cands = []
        for p in raw:
            if not (p.get("marks") or {}).get(str(a.hold)):
                continue
            w = window_rows(p, cap, a)
            if w is None or w[1][1]["big_c"] >= a.big_sol:
                continue
            S = w[1][0]
            path = ride_path(p, S, a.fee_bps)
            if not path:
                continue
            i, kind = _exit_walk(path, S, a.hold, a.sl, a.trail, a.sl_delay, a.tp)
            if i is None:
                continue
            v = path[i][1]
            if a.fill == "next" and kind != "hold" and i + 1 < len(path):
                v = path[i + 1][1]
            c = cover_at(p, cap) or {}
            f = w[0]
            cands.append({"S": S, "net": v - S - a.fixed, "h": int(p["mig_bt"] >= mid_bt), "rts": f.get("round_trip_share"),
                          "top10": f.get("top10"), "top1": f.get("top1"), "c": c, "bt": p["mig_bt"], "mint": p.get("mint") or ""})
        rts_ok = [c for c in cands if c["rts"] is not None and c["rts"] <= a.rts]
        g10 = a.max_top10 or 0.5
        base = [c for c in rts_ok if c["top10"] is None or c["top10"] < g10]

        def line(rr, label):
            if not rr:
                return "   %-28s n   0" % label
            x = [r["net"] / r["S"] * 100 for r in rr]
            hs = [[r for r in rr if r["h"] == k] for k in (0, 1)]
            return "   %-28s n %3d  mean %+6.1f%%  med %+6.1f%%  SOL %+7.3f (%+6.2f/d)  h1 SOL %+.3f | h2 SOL %+.3f" % (
                label, len(rr), statistics.mean(x), statistics.median(x), sum(r["net"] for r in rr),
                sum(r["net"] for r in rr) / days, sum(r["net"] for r in hs[0]), sum(r["net"] for r in hs[1]))
        cvb = [c["c"]["cov"] for c in base if c["c"].get("cov") is not None]
        print("\n== CAP %.1f: %d candidates, %d pass rts, %d base (top10 < %.2f). Base coverage: known %d, < 0.95 %d, "
              "< 0.9 %d, < 0.7 %d" % (cap, len(cands), len(rts_ok), len(base), g10, len(cvb),
                                     sum(1 for x in cvb if x < 0.95), sum(1 for x in cvb if x < 0.9), sum(1 for x in cvb if x < 0.7)))
        print(line(base, "BASE (as live today)"))
        ga = [c for c in rts_ok if (c["c"].get("top10_adj") if c["c"] else c["top10"]) is None
              or (c["c"].get("top10_adj") if c["c"] else c["top10"]) < g10]
        print(line(ga, "A: top10_adj < %.2f" % g10))
        print(line([c for c in base if c not in ga], "   A skips from base"))
        print(line([c for c in ga if c not in base], "   A adds to base"))
        for X in flist(a.cov_list):
            gb = [c for c in base if c["c"].get("cov") is None or c["c"]["cov"] >= X]
            print(line(gb, "B: skip coverage < %.2f" % X))
            print(line([c for c in base if c not in gb], "   B skips"))
        low = sorted((c for c in rts_ok if c["c"].get("cov") is not None and c["c"]["cov"] < 0.95), key=lambda c: c["bt"])
        print("  rts-passing trades with coverage < 0.95 (date, mint, cov, unaccounted, lossy txs, slots after launch of the "
              "first, top1 / top10 as booked -> adjusted, net %, in base?):")
        for c in low:
            k = c["c"]
            print("     %s %-10s cov %.3f miss %.3f lossy %d @%s  t1 %.3f t10 %s -> t1 %.3f t10 %.3f  %+6.1f%%  %s" % (
                time.strftime("%m-%d %H:%M", time.gmtime(c["bt"])), c["mint"][:10], k["cov"], k["miss"], k["lossy"],
                k["lossy_slot"], c["top1"] or 0, "%.3f" % c["top10"] if c["top10"] is not None else "?", k["top1_adj"],
                k["top10_adj"], c["net"] / c["S"] * 100, "base" if c in base else "-"))


def cmd_filters(a) -> None:
    """12-21 Jerome: 'this is a pretty crazy mean% per trade, comparable to Shortbook really. Could you think about any
    more filters we could apply to increase mean and overall SOL profitability?' On top of the live ride gate (cap,
    no-big, rts, top10 < --max-top10) and live exit (hold, SL from --sl-delay, trail, TP), every entry feature cut at
    its deciles as a SKIP rule (low or high tail). A rule must raise BOTH the kept mean %% and the total SOL (= the
    skipped trades lose in sum). Honest checks: pick the best rule on one time half (cuts from that half only),
    score it on the other; the same pick-and-score repeated on shuffled outcomes (within each half) = how often
    luck alone does as well. Then SIZE instead of skip: fire at a bigger cap (--size-caps) when the rule says the
    trade is good, else at the live cap."""
    import random
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    evs = {r["pool"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)}
    scale = max(len(evs) / len(raw), 1.0) if evs else 1.0
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    rng = random.Random(a.seed)
    cap = float(a.caps.split(",")[0])
    g10 = a.max_top10
    rows = []
    for p in raw:
        r = _ride_one(p, cap, a, g10)
        if r is not None:
            rows.append((p, r[0], r[1], r[2], int(p["mig_bt"] >= mid_bt)))
    print("FILTERS: live ride set cap %.1f SOL, no-big, rts <= %.2f, top10 < %s, hold %d s, SL %s from +%g s, trail %s, "
          "TP %s, fill at the %s read, pool fee %g bps, fixed %.4f SOL. %d pools over %.1f d (x%.2f to live); half = "
          "before / after %s UTC." % (cap, a.rts, g10 or "off", a.hold, a.sl or "off", a.sl_delay, a.trail or "off",
                                       a.tp or "off", "NEXT" if a.fill == "next" else "tripping", a.fee_bps, a.fixed,
                                       len(raw), days, scale, time.strftime("%m-%d %H:%M", time.gmtime(mid_bt))))
    if len(rows) < 20:
        print("too few trades (%d)" % len(rows))
        return
    pc = lambda rr: [r[2] / r[1] * 100 for r in rr]
    def summ(rr, label):
        if not rr:
            return "   %-34s n   0" % label
        h = [[r for r in rr if r[4] == k] for k in (0, 1)]
        m = lambda xs: "%+6.1f%%" % statistics.mean(pc(xs)) if xs else "    n/a"
        return ("   %-34s n %3d (%5.1f/d live)  mean %+6.1f%%  med %+6.1f%%  win %3.0f%%  SOL %+7.3f (%+.2f/d live)  "
                "h1 %s SOL %+.3f | h2 %s SOL %+.3f" % (
                    label, len(rr), len(rr) / days * scale, statistics.mean(pc(rr)), statistics.median(pc(rr)),
                    100 * sum(1 for x in pc(rr) if x > 0) / len(rr), sum(r[2] for r in rr),
                    sum(r[2] for r in rr) / days * scale, m(h[0]), sum(r[2] for r in h[0]), m(h[1]),
                    sum(r[2] for r in h[1])))
    print("\n== BASE (live rule)")
    print(summ(rows, "all"))
    keys = [k for k in FEATS + FILT_EXTRA if k not in ("round_trip_share",) and k not in ("mayhem", "cashback")]
    keys += ["mayhem", "cashback"]
    if getattr(a, "filt_keys", None):
        keys = list(a.filt_keys)

    # 1) every rule on the whole set (cuts from the whole set): in-sample view, kept only if both halves gain
    rules = _filt_rules(rows, keys)
    res = []
    for rule in rules:
        sk = [r for r in rows if _skip(r[3], rule)]
        if len(sk) < a.min_skip or len(sk) >= len(rows) - 5:
            continue
        kept = [r for r in rows if not _skip(r[3], rule)]
        d = [-sum(r[2] for r in sk if r[4] == h) for h in (0, 1)]
        dm = statistics.mean(pc(kept)) - statistics.mean(pc(rows))
        res.append((rule, sk, kept, d, dm))
    good = [x for x in res if min(x[3]) > 0 and x[4] > 0]
    good.sort(key=lambda x: -min(x[3]))
    print("\n== RULES that raise mean AND total SOL in BOTH halves (in-sample cuts; %d of %d rules tested; with this "
          "many rules some pass by luck, see the pick / shuffle checks below). Top %d by the worse half, at most 2 per feature:" % (
              len(good), len(res), a.filt_top))
    print("   %-30s %4s %8s %8s %8s %8s %8s %8s" % ("skip when", "skip", "skipMn%", "keptMn%", "dMean", "dSOL/d",
                                                    "h1 dSOL", "h2 dSOL"))
    per, shown = {}, []
    for x in good:
        if per.get(x[0][0], 0) < 2:
            per[x[0][0]] = per.get(x[0][0], 0) + 1
            shown.append(x)
    for rule, sk, kept, d, dm in shown[:a.filt_top]:
        print("   %-30s %4d %+7.1f%% %+7.1f%% %+7.1f  %+7.3f %+8.3f %+8.3f" % (
            "%s %s %.4g" % rule, len(sk), statistics.mean(pc(sk)), statistics.mean(pc(kept)), dm,
            (d[0] + d[1]) / days * scale, d[0], d[1]))
    # features most often in passing rules
    cnt = {}
    for x in good:
        cnt[x[0][0]] = cnt.get(x[0][0], 0) + 1
    if cnt:
        print("   features in passing rules: " + ", ".join("%s %d" % kv for kv in sorted(cnt.items(),
                                                                                   key=lambda kv: -kv[1])[:12]))

    # 2) walk-forward: pick on one half (cuts from that half), score on the other; shuffle control. Features never
    # change under the shuffle, so each half's rules + skip masks are built once.
    print("\n== PICK ON ONE HALF, SCORE ON THE OTHER (cuts from the training half only)")
    halves = [[r for r in rows if r[4] == h] for h in (0, 1)]
    cands = []
    for tr_h, te_h in ((0, 1), (1, 0)):
        rr_tr, rr_te = halves[tr_h], halves[te_h]
        cs = []
        for rule in _filt_rules(rr_tr, keys):
            m_tr = [k for k, r in enumerate(rr_tr) if _skip(r[3], rule)]
            if len(m_tr) < a.min_skip or len(m_tr) >= len(rr_tr) - 3:
                continue
            cs.append((rule, m_tr, [k for k, r in enumerate(rr_te) if _skip(r[3], rule)]))
        cands.append(cs)

    def pick_score(tr_h, n_tr, n_te):
        best, bd = None, 0.0
        for c in cands[tr_h]:
            g = -sum(n_tr[k] for k in c[1])
            if g > bd:
                best, bd = c, g
        if best is None:
            return None, 0.0, 0.0
        return best, bd, -sum(n_te[k] for k in best[2])

    real = []
    for tr_h, te_h in ((0, 1), (1, 0)):
        rr_te = halves[te_h]
        best, bd, ts = pick_score(tr_h, [r[2] for r in halves[tr_h]], [r[2] for r in rr_te])
        real.append(ts)
        if best is None:
            print("   pick on h%d: no rule skips >= %d and gains" % (tr_h + 1, a.min_skip))
            continue
        rule = best[0]
        kept = [r for k, r in enumerate(rr_te) if k not in set(best[2])]
        print("   pick on h%d -> skip '%s %s %.4g' (h%d +%.3f SOL) scored on h%d: skips %d of %d, dSOL %+.3f, kept mean "
              "%+.1f%% vs %+.1f%%" % (tr_h + 1, rule[0], rule[1], rule[2], tr_h + 1, bd, te_h + 1, len(best[2]),
                                     len(rr_te), ts, statistics.mean(pc(kept)) if kept else 0,
                                     statistics.mean(pc(rr_te))))
    ge = 0
    for _ in range(a.filt_sims):
        tot = 0.0
        sh = []
        for h in (0, 1):
            xs = [r[2] for r in halves[h]]
            rng.shuffle(xs)
            sh.append(xs)
        for tr_h, te_h in ((0, 1), (1, 0)):
            tot += pick_score(tr_h, sh[tr_h], sh[te_h])[2]
        ge += tot >= sum(real) - 1e-12
    print("   out-of-sample dSOL both picks %+.3f; shuffled outcomes did as well in %d of %d runs (p %.3f; low = a real "
          "filter, high = what the search finds by luck)" % (sum(real), ge, a.filt_sims, ge / max(a.filt_sims, 1)))

    # 3) size instead of skip: bigger cap when the rule says good, else the live cap
    scaps = [float(x) for x in a.size_caps.split(",") if x.strip()]
    if scaps:
        print("\n== SIZE UP INSTEAD OF SKIP: fire at the bigger cap B (curve entry with <= B SOL left, its own live gates, "
              "rule read at that entry) when the rule does NOT say skip, else wait for the live cap %.1f" % cap)
        sz_rules = [x[0] for x in shown[:a.size_top]]
        for B in scaps:
            big = {}
            for p in raw:
                r = _ride_one(p, B, a, g10)
                if r is not None:
                    big[p["pool"]] = (p, r[0], r[1], r[2], int(p["mig_bt"] >= mid_bt))
            allB = list(big.values())
            print(summ(allB, "everything at cap %.1f" % B))
            base_by = {r[0]["pool"]: r for r in rows}
            for rule in sz_rules:
                mix = []
                for p in raw:
                    b = big.get(p["pool"])
                    if b is not None and not _skip(b[3], rule):
                        mix.append(b)
                    elif p["pool"] in base_by:
                        mix.append(base_by[p["pool"]])
                print(summ(mix, "cap %.1f unless %s %s %.4g" % ((B,) + rule)))
                filt = [r for r in rows if not _skip(r[3], rule)]
                print(summ(filt, "   vs skip-only at cap %.1f" % cap))
    print()


def sl_delay_table(sel, a, mid_bt, days, sls) -> None:
    """12-19 Jerome: AspeYeNt (-32.9%) and 3is7YNTe (-17.9%) hit SL 15 on the first reads after the migration and then
    pumped (+44% at +60 s). Same hold / trail (--delay-at), SL x 'SL armed only from t >= D s after the migration'."""
    try:
        H, tr = [float(x) for x in a.delay_at.split("/")]
    except ValueError:
        print("   bad --delay-at %r (want HOLD/TRAIL)" % a.delay_at)
        return
    delays = [float(x) for x in a.sl_delays.split(",")]
    trips = [0, 0, 0, 0]
    for _p, S, path in sel:            # where the plain SL 15 (no delay) trips: how early
        for t, v in path:
            if t > H:
                break
            if v <= S * 0.85:
                trips[0] += 1
                trips[1] += t <= 2
                trips[2] += t <= 5
                trips[3] += t <= 10
                break
    print("   -- SL DELAY (hold %g, trail %s, TP off): SL checked only on reads >= D s after the migration --" % (
        H, "off" if not tr else "%g" % tr))
    print("   SL 15 with no delay trips in %d of %d trades: %d by +2 s, %d by +5 s, %d by +10 s" % (
        trips[0], len(sel), trips[1], trips[2], trips[3]))
    print("   cell = mean%% (h1/h2) [sl exits]; fills AT the read (live sells 1-2 slots later)")
    print("   %7s " % "SL" + " ".join("%-26s" % ("D %gs" % d) for d in delays))
    for sl in sls:
        row = []
        for d in delays:
            pct, h1, h2, nsl = [], [], [], 0
            for p, S, path in sel:
                net, kind = exit_rule(path, S, a.fixed, int(H), sl, 0, tr, d)
                if net is None:
                    continue
                pc = net / S * 100
                pct.append(pc)
                (h1 if p["mig_bt"] < mid_bt else h2).append(pc)
                nsl += kind == "sl"
            row.append("%-26s" % ("%+5.1f (%+5.1f/%+5.1f) [%d]" % (
                statistics.mean(pct), statistics.mean(h1) if h1 else 0, statistics.mean(h2) if h2 else 0, nsl)
                if pct else "-"))
        print("   %7s " % ("off" if not sl else "%g" % sl) + " ".join(row))
    print()


def ride_path_slots(p: dict, S: float, fee_bps: float):
    """Like ride_path, with the slot of each read and whether it is a fine read (pool's first ~100 txs) or a mark:
    (t_after_migration_s, slot, bag value SOL, fine)."""
    tok = curve_tokens(S)
    if not tok:
        return None
    seq = [(p["mig_bt"], p.get("mig_slot") or 0, p["seed_sol"], p["seed_tok"], True)]
    seq += [(e[0], e[1] or 0, e[4], e[5], True) for e in p.get("early") or []]
    seq += [(v[0], v[1] or 0, v[2], v[3], False) for v in (p.get("marks") or {}).values() if v]
    seq.sort(key=lambda x: (x[0], x[1]))
    boost = p.get("boost")
    if boost is None or boost < 0 or boost > 60:
        boost = max(0.0, REAL_END - p["seed_sol"])
    fee = fee_bps / 1e4
    return [(t - p["mig_bt"], sl, min(q, (1 - fee) * (q + boost) * tok / (b + tok)), fine) for t, sl, q, b, fine in seq]


def sl_fills(path, S: float, hold: int, sl: float, lags):
    """The SL trigger read (first read <= cost x (1 - sl) within the hold) and the bag value if the sell fills at that
    read (lag 'read') or at the pool state after slot trigger_slot + k for each k in lags (our real send -> land lag).
    None when the stop never trips."""
    trig = None
    for i, (t, slot, v, fine) in enumerate(path):
        if t > hold:
            break
        if v <= S * (1 - sl / 100.0):
            trig = i
            break
    if trig is None:
        return None
    t0, s0, v0, fine0 = path[trig]
    prev_t = path[trig - 1][0] if trig > 0 else t0
    out = {"t": t0, "fine": fine0, "gap_s": t0 - prev_t, "read": v0}
    for k in lags:                         # pool state after slot s0 + k: last read at / after the trigger in it
        inside = [x for x in path[trig + 1:] if x[1] and x[1] <= s0 + k]
        out["lag%d" % k] = inside[-1][2] if inside else v0
    later = [x for x in path[trig + 1:]]
    out["next"] = later[0][2] if later else v0
    out["next_dt"] = (later[0][0] - t0) if later else 0
    return out


def cmd_slgap(a) -> None:
    """12-19 Jerome: 'how often will the SL fail and what impact may that have on the overall return?' For the chosen
    ride (cap, rts filter, no-big class, hold --hold, SL --sl): every SL exit priced at the read that trips it (what
    the exits grid assumes) vs the pool state 1/2/3/4 slots later (our sell's real send -> land lag) and the next read;
    distribution of the fill vs the stop level, and the whole book's return under each fill model, both halves."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    lags = [0, 1, 2, 3]
    print("SL GAP: COMPLETE ride, no-big class, round_trip_share <= %.2f, hold %d s, SL %g%%, pool fee %g bps, fixed "
          "%.4f SOL. %d pools; half = before / after %s UTC." % (
              a.rts, a.hold, a.sl, a.fee_bps, a.fixed, len(raw), time.strftime("%m-%d %H:%M", time.gmtime(mid_bt))))
    print("  'read' = sell fills at the pool read that trips the stop (the exits grid). 'end slot +k' = sell fills at the "
          "pool state at the END of slot trigger+k (+0 = rest of the trigger slot; live sells land ~1-2 slots after "
          "the trigger, and filling at the end of the landing slot is the conservative case). A trigger on a coarse "
          "MARK read (past the pool's first ~100 txs) has no slot-level path behind it: its +k rows equal the read "
          "and the true gap is unknown (counted separately).\n")
    for cap in [float(x) for x in a.caps.split(",")]:
        rows = []
        for p in raw:
            if not (p.get("marks") or {}).get(str(a.hold)):
                continue
            w = window_rows(p, cap, a)
            if w is None or w[1][1]["big_c"] >= a.big_sol:
                continue
            r = w[0].get("round_trip_share")
            if r is None or r > a.rts:
                continue
            S = w[1][0]
            path = ride_path_slots(p, S, a.fee_bps)
            if not path:
                continue
            last = [v for t, _s, v, _f in path if t <= a.hold]
            if not last:
                continue
            f = sl_fills(path, S, a.hold, a.sl, lags)
            rows.append((p, S, last[-1], f))
        n = len(rows)
        trips = [(p, S, f) for p, S, _h, f in rows if f]
        print("== CAP %.1f SOL: %d trades, SL trips %d (%.0f%%)" % (cap, n, len(trips), 100 * len(trips) / max(n, 1)))
        if not n:
            continue
        fine = [x for x in trips if x[2]["fine"]]
        print("   trigger on a fine read (slot-level path) %d, on a coarse mark %d (median gap to the read before: "
              "%.0f s)" % (len(fine), len(trips) - len(fine),
                           statistics.median([x[2]["gap_s"] for x in trips if not x[2]["fine"]]) if
                           len(trips) > len(fine) else 0))
        if trips:
            print("   SL exit fill vs cost (%%), all trips: %8s %8s %8s %8s %8s | worse than -%g%% / -30%% / -50%%" % (
                "median", "mean", "p10", "worst", "n", a.sl))
            for key, label in [("read", "at trigger read")] + [("lag%d" % k, "end slot +%d" % k) for k in lags] + [("next", "next read")]:
                pc = [(x[2][key] - x[1] - a.fixed) / x[1] * 100 for x in trips]
                pcs = sorted(pc)
                print("     %-16s %+8.1f %+8.1f %+8.1f %+8.1f %8d | %d / %d / %d" % (
                    label, statistics.median(pc), statistics.mean(pc), pcs[len(pcs) // 10], pcs[0], len(pc), sum(1 for v in pc if v < -a.sl - 0.5), sum(1 for v in pc if v < -30),
                    sum(1 for v in pc if v < -50)))
            nd = [x[2]["next_dt"] for x in trips]
            print("     (next read comes a median %.1f s after the trigger read)" % statistics.median(nd))
        print("   WHOLE BOOK return per fill model (non-SL trades exit at the hold read either way):")
        print("     %-16s %8s %8s %6s %9s %8s %8s" % ("SL fills at", "mean%", "med%", "win", "SOL/tr", "h1", "h2"))
        for key, label in [("read", "trigger read")] + [("lag%d" % k, "end slot +%d" % k) for k in lags] + [("next", "next read"), ("none", "no SL")]:
            pc, sol, h1, h2 = [], [], [], []
            for p, S, v_hold, f in rows:
                v = v_hold if (f is None or key == "none") else f[key]
                net = v - S - a.fixed
                pc.append(net / S * 100)
                sol.append(net)
                (h1 if p["mig_bt"] < mid_bt else h2).append(net / S * 100)
            print("     %-16s %+8.1f %+8.1f %5.0f%% %+9.4f %+8.1f %+8.1f" % (
                label, statistics.mean(pc), statistics.median(pc), 100 * sum(1 for v in pc if v > 0) / len(pc),
                statistics.mean(sol), statistics.mean(h1) if h1 else float("nan"),
                statistics.mean(h2) if h2 else float("nan")))
        if trips:
            print("   worst 8 SL exits (by end slot +2):")
            for p, S, f in sorted(trips, key=lambda x: x[2]["lag2"])[:8]:
                print("     %s  size %.2f  trip +%.1f s %s  read %+6.1f%%  +1 %+6.1f%%  +2 %+6.1f%%  next %+6.1f%%" % (
                    p["mint"][:8], S, f["t"], "fine" if f["fine"] else "MARK",
                    (f["read"] - S) / S * 100, (f["lag1"] - S) / S * 100, (f["lag2"] - S) / S * 100,
                    (f["next"] - S) / S * 100))
        print()


def _r(v):
    return None if v is None else round(v, 3)



def max_dd(nets):
    """Peak-to-trough drop of the cumulative SOL P&L (start at 0), plus the worst losing streak (count, SOL)."""
    cum = peak = dd = 0.0
    run_n = run_sol = best_n = 0
    best_sol = worst_sol = 0.0
    for v in nets:
        cum += v
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
        if v < 0:
            run_n += 1
            run_sol += v
            best_n = max(best_n, run_n)
            worst_sol = min(worst_sol, run_sol)
        else:
            run_n, run_sol = 0, 0.0
    return dd, best_n, worst_sol


def cmd_drawdown(a) -> None:
    """12-19 Jerome: 'every cap in between' + 'the drawdown report to see how much sol we should be loading for each
    cap', at one exit rule (default the live one: hold 30, SL 15, trail 10). COMPLETE ride, no-big, rts filter."""
    import random
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    evs = {r["pool"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)}
    scale = max(len(evs) / len(raw), 1.0) if evs else 1.0
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    lo, hi, st = [float(x) for x in a.grid.split(":")]
    caps = []
    c = lo
    while c <= hi + 1e-9:
        caps.append(round(c, 4))
        c += st
    rng = random.Random(a.seed)
    if a.max_top10 > 0:
        print("TOP10 GATE: rides skipped when the top 10 wallets hold >= %.2f of supply at entry (live "
              "GRAD_RIDE_MAX_TOP10)" % a.max_top10)
    print("DRAWDOWN: COMPLETE ride, no-big, round_trip_share <= %.2f, exit hold %d s / SL %s / TP %s / trail %s, fee "
          "%g bps, fixed %.4f SOL. Sample %d pools over %.1f d = 1 in %.2f of the %d real migrations (fetch order is "
          "random), so live trades/day = sample x %.2f." % (
              a.rts, a.hold, a.sl or "off", a.tp or "off", a.trail or "off", a.fee_bps, a.fixed, len(raw), days,
              scale, len(evs), scale))
    print("  buy = biggest remainder bought at that cap (x fee) + reserve %.2f SOL. HIST = the sample's own trades in "
          "time order (sample pace). SIM = %d reshuffles with replacement of the cap's trades over %d live days "
          "(%s trades), max drawdown p50 / p95 / p99; trades assumed independent, one at a time. WALLET = buy + "
          "%.1f x SIM p99 drawdown (margin). Streak = most losses in a row and the most SOL lost in a row.\n" % (
              a.reserve, a.sims, a.horizon_days, "live/day x days", a.margin))
    hdr = ("%5s %4s %6s %6s %6s %7s %7s %7s | %6s %4s %6s %6s | %6s %6s %6s %4s | %6s %6s" % (
        "cap", "n", "live/d", "mean%", "med%", "SOL/tr", "SOL/d", "h1/h2%", "histDD", "strk", "strkSOL", "worst",
        "DDp50", "DDp95", "DDp99", "sk95", "buy", "WALLET"))
    print(hdr)
    print("-" * len(hdr))
    hmax = a.hold
    for cap in caps:
        rows = []
        for p in raw:
            if not (p.get("marks") or {}).get(str(hmax)):
                continue
            w = window_rows(p, cap, a)
            if w is None or w[1][1]["big_c"] >= a.big_sol:
                continue
            r = w[0].get("round_trip_share")
            if r is None or r > a.rts:
                continue
            if a.max_top10 > 0 and w[0].get("top10") is not None and w[0]["top10"] >= a.max_top10:
                continue
            S = w[1][0]
            path = ride_path(p, S, a.fee_bps)
            if not path:
                continue
            net, _k = exit_rule(path, S, a.fixed, a.hold, a.sl, a.tp, a.trail, a.sl_delay)
            if net is not None:
                rows.append((p["mig_bt"], S, net))
        if len(rows) < 5:
            print("%5.1f %4d   too few trades" % (cap, len(rows)))
            continue
        nets = [v for _t, _S, v in rows]
        pct = [v / S * 100 for _t, S, v in rows]
        h1 = [v / S * 100 for t, S, v in rows if t < mid_bt]
        h2 = [v / S * 100 for t, S, v in rows if t >= mid_bt]
        live_day = len(rows) / days * scale
        dd, sk, sks = max_dd(nets)
        horizon = max(int(round(live_day * a.horizon_days)), len(rows))
        sims, sks_sim = [], []
        for _ in range(a.sims):
            d, k, _x = max_dd(rng.choice(nets) for _i in range(horizon))
            sims.append(d)
            sks_sim.append(k)
        sims.sort()
        sks_sim.sort()
        q = lambda xs, f: xs[min(len(xs) - 1, int(f * len(xs)))]
        buy = max(S for _t, S, _v in rows) + a.reserve
        print("%5.1f %4d %6.1f %+6.1f %+6.1f %+7.4f %+7.3f %+3.0f/%+3.0f | %6.3f %4d %+6.3f %+6.3f | %6.3f %6.3f %6.3f "
              "%4d | %6.2f %6.2f" % (
                  cap, len(rows), live_day, statistics.mean(pct), statistics.median(pct), statistics.mean(nets),
                  statistics.mean(nets) * live_day, statistics.mean(h1) if h1 else 0, statistics.mean(h2) if h2 else 0,
                  dd, sk, sks, min(nets), q(sims, 0.5), q(sims, 0.95), q(sims, 0.99), q(sks_sim, 0.95), buy,
                  buy + a.margin * q(sims, 0.99)))
    print("\n  Read: WALLET is what to load so a p99 bad run over %d days (x %.1f margin) still leaves enough for the "
          "next full-cap buy. If SOL/d is negative the drawdown grows without bound: no wallet size fixes that." % (
              a.horizon_days, a.margin))



# -- copycat clusters (12-19 Jerome: three SANTANA curves graduated together, ours dumped -34%) ----------------------
def norm_name(x) -> str:
    return re.sub(r"[^0-9a-z]", "", (x or "").lower())


def cmd_names(a) -> None:
    """Name + ticker of every real migration's mint via Helius DAS getAssetBatch (1,000 mints per call, counted as
    10 credits) -> d/names.jsonl; a rerun fetches only mints not saved yet."""
    out = os.path.join(a.dir, "names.jsonl")
    have = {r["mint"] for r in read_jsonl(out)}
    mints = sorted({r["mint"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)} - have)
    calls = (len(mints) + 999) // 1000
    print("real-migration mints without a name: %d -> %d getAssetBatch calls, ~%d credits (cap %d)" % (
        len(mints), calls, calls * 10, a.max_credits), flush=True)
    rpc = RPC(a.rps, a.max_credits)
    with open(out, "a") as fh:
        for i in range(0, len(mints), 1000):
            chunk = mints[i:i + 1000]
            try:
                res = rpc.call("getAssetBatch", {"ids": chunk}, 10)
            except CapReached:
                print("credit cap reached", flush=True)
                break
            if res is None:
                print("  batch %d failed, rerun to retry" % (i // 1000), flush=True)
                continue
            got = {}
            for r in res:
                if not r:
                    continue
                md = (r.get("content") or {}).get("metadata") or {}
                got[r.get("id")] = (md.get("name"), md.get("symbol"))
            for m in chunk:
                nm, sy = got.get(m, (None, None))
                fh.write(json.dumps({"mint": m, "name": nm, "symbol": sy}) + "\n")
            fh.flush()
            print("  %d / %d mints, credits %d" % (min(i + 1000, len(mints)), len(mints), rpc.credits), flush=True)
    print("names done, credits used %d" % rpc.credits, flush=True)
    created_pass(a, rpc)


def twin_keys(names: dict, mint: str) -> set:
    nm, sy = names.get(mint, ("", ""))
    return {k for k in {("n", nm), ("s", sy)} if k[1]}


def created_pass(a, rpc) -> None:
    """Curve creation time of every real-migration mint sharing a name or ticker with a fetched pool (the copycat
    'live twin' test needs it) -> d/created.jsonl, one getTransactionsForAddress (mint, oldest first, 1 sig) per
    mint, counted as 10 credits. Fetched pools carry created_bt already. Resumable."""
    names = {r["mint"]: (norm_name(r.get("name")), norm_name(r.get("symbol"))) for r in
             read_jsonl(os.path.join(a.dir, "names.jsonl"))}
    out = os.path.join(a.dir, "created.jsonl")
    have = {r["mint"] for r in read_jsonl(out)}
    fetched = {p["mint"]: p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values()}
    keys = set()
    for m in fetched:
        keys |= twin_keys(names, m)
    real = {r["mint"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)}
    want = sorted(m for m in real if m not in have and not (fetched.get(m) or {}).get("created_bt")
                  and twin_keys(names, m) & keys)
    print("twin mints without a creation time: %d -> ~%d credits" % (len(want), len(want) * 10), flush=True)
    with open(out, "a") as fh:
        for i, m in enumerate(want):
            try:
                res = rpc.call("getTransactionsForAddress", [m, {"transactionDetails": "signatures", "limit": 1,
                                                                  "sortOrder": "asc"}], 10)
            except CapReached:
                print("credit cap reached, rerun with a bigger --max-credits", flush=True)
                break
            if res is None:
                continue
            data = res.get("data") if isinstance(res, dict) else res
            bt = (data or [{}])[0].get("blockTime") if data else None
            fh.write(json.dumps({"mint": m, "created_bt": bt}) + "\n")
            fh.flush()
            if (i + 1) % 100 == 0:
                print("  %d / %d, credits %d" % (i + 1, len(want), rpc.credits), flush=True)
    print("done, credits used %d" % rpc.credits)


def ride_trades(raw, cap, a):
    """The live COMPLETE ride set at one cap (no-big, rts filter) priced with the exit rule -> [(pool row, S, net)]."""
    out = []
    for p in raw:
        if not (p.get("marks") or {}).get(str(a.hold)):
            continue
        w = window_rows(p, cap, a)
        if w is None or w[1][1]["big_c"] >= a.big_sol:
            continue
        r = w[0].get("round_trip_share")
        if r is None or r > a.rts:
            continue
        cut10 = getattr(a, "max_top10", 0) or 0   # 12-20 live gate GRAD_RIDE_MAX_TOP10 (top10 None = full history missing: kept, as rugsign)
        if cut10 > 0 and w[0].get("top10") is not None and w[0]["top10"] >= cut10:
            continue
        S = w[1][0]
        path = ride_path(p, S, a.fee_bps)
        if not path:
            continue
        net, _k = exit_rule(path, S, a.fixed, a.hold, a.sl, a.tp, a.trail, a.sl_delay)
        if net is not None:
            out.append((p, S, net))
    return out


def cmd_copycat(a) -> None:
    """Split the live ride set by whether ANOTHER real migration with the same name or ticker (case / punctuation
    ignored) graduated within +-X min. Universe for the look-up = every real migration in events.jsonl (not only the
    fetched sample), names from names.jsonl (run `names` first)."""
    names = {r["mint"]: (norm_name(r.get("name")), norm_name(r.get("symbol"))) for r in
             read_jsonl(os.path.join(a.dir, "names.jsonl"))}
    if not names:
        print("no names.jsonl: run `names` first")
        return
    evs = {}
    for r in read_jsonl(os.path.join(a.dir, "events.jsonl")):
        if is_real(r, a) and (r["pool"] not in evs or r["slot"] < evs[r["pool"]]["slot"]):
            evs[r["pool"]] = r
    by_key = {}
    for e in evs.values():
        nm, sy = names.get(e["mint"], ("", ""))
        for k in {("n", nm), ("s", sy)}:
            if k[1]:
                by_key.setdefault(k, []).append((int(e["bt"]), e["mint"]))
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    named = sum(1 for e in evs.values() if any(names.get(e["mint"], ("", ""))))
    print("COPYCAT: ride COMPLETE, no-big, rts <= %.2f, hold %d s, SL %s (from %g s), TP %s, trail %s. Look-up "
          "universe %d real migrations, %d with a name or ticker. Copycat = another mint with the same name OR ticker "
          "graduated near ours.\n" % (a.rts, a.hold, a.sl or "off", a.sl_delay, a.tp or "off", a.trail or "off",
                                           len(evs), named))

    def stats(rows, label):
        if not rows:
            return "   %-22s n   0" % label
        pc = [v / S * 100 for _p, S, v in rows]
        h1 = [v / S * 100 for p, S, v in rows if p["mig_bt"] < mid_bt]
        h2 = [v / S * 100 for p, S, v in rows if p["mig_bt"] >= mid_bt]
        f = lambda xs: "%+6.1f" % statistics.mean(xs) if xs else "   n/a"
        return ("   %-22s n %3d mean %+6.1f%% med %+6.1f%% win %3.0f%% SOL/tr %+.4f total %+7.3f | h1 %s (n %d) h2 %s "
                "(n %d)" % (label, len(rows), statistics.mean(pc), statistics.median(pc),
                            100 * sum(1 for v in pc if v > 0) / len(pc), statistics.mean(v for _p, _S, v in rows),
                            sum(v for _p, _S, v in rows), f(h1), len(h1), f(h2), len(h2)))
    created = {r["mint"]: r.get("created_bt") for r in read_jsonl(os.path.join(a.dir, "created.jsonl"))}
    for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values():
        if p.get("created_bt"):
            created[p["mint"]] = p["created_bt"]
    wins = [float(x) for x in a.copy_windows.split(",")]

    def twins_of(p):
        """-> (past twins by window, live twins, live twins with unknown creation). Reference time = our
        migration (our buy is seconds before it). Past = graduated in the X min before; live = created before
        and graduated after (still an open curve when we fire)."""
        past = {X: set() for X in wins}
        live, unk = set(), set()
        t = p["mig_bt"]
        for k in twin_keys(names, p["mint"]):
            for bt, m in by_key.get(k, []):
                if m == p["mint"]:
                    continue
                for X in wins:
                    if t - X * 60 <= bt < t:
                        past[X].add(m)
                if bt > t:
                    c = created.get(m)
                    if c is None:
                        unk.add(m)
                    elif c < t:
                        live.add(m)
        return past, live, unk

    print("Past = twin graduated in the X min BEFORE our migration (live can see it). Live twin = twin curve "
          "created before our migration and graduated after it (open at fire time; twins that never graduated "
          "are not in the data, so this undercounts). Creation times known for %d mints (run `names` to fill).\n"
          % len(created))
    for cap in [float(x) for x in a.caps.split(",")]:
        rows = ride_trades(raw, cap, a)
        tw = [(p, S, v, twins_of(p)) for p, S, v in rows]
        print("== CAP %.1f SOL: %d trades (no name for %d, live-twin check missing a creation time for %d)" % (
            cap, len(rows), sum(1 for p, _S, _v in rows if not any(names.get(p["mint"], ("", "")))),
            sum(1 for *_x, t in tw if t[2])))
        print(stats(rows, "all"))
        print("  live twin (open curve with the same name / ticker at fire time):")
        print(stats([(p, S, v) for p, S, v, t in tw if t[1]], "copycat"))
        print(stats([(p, S, v) for p, S, v, t in tw if not t[1]], "rest of book"))
        for X in wins:
            print("  past-only %g min:" % X)
            print(stats([(p, S, v) for p, S, v, t in tw if t[0][X]], "copycat"))
            print(stats([(p, S, v) for p, S, v, t in tw if not t[0][X]], "rest of book"))
            print("  past %g min OR live twin:" % X)
            print(stats([(p, S, v) for p, S, v, t in tw if t[0][X] or t[1]], "copycat"))
            print(stats([(p, S, v) for p, S, v, t in tw if not (t[0][X] or t[1])], "rest of book"))
        # rank among same-name curves (Jerome: the first curve with a name does well, the later ones are scams)
        first, later, alone, unk_rank = [], [], [], 0
        for p, S, v in rows:
            mine = created.get(p["mint"])
            near = set()
            for k in twin_keys(names, p["mint"]):
                near |= {m for bt, m in by_key.get(k, []) if m != p["mint"] and abs(bt - p["mig_bt"]) <= a.rank_h * 3600}
            if not near:
                alone.append((p, S, v))
                continue
            cs = [created.get(m) for m in near]
            if mine is None or any(c is None for c in cs):
                unk_rank += 1
                if mine is None or not any(c is not None and c < mine for c in cs):
                    continue
            (later if any(c is not None and c < mine for c in cs) else first).append((p, S, v))
        print("  rank among same-name / ticker real migrations graduating within +-%g h (creation time order; "
              "'later' is knowable at fire time):" % a.rank_h)
        print(stats(first, "first of its name"))
        print(stats(later, "later copy"))
        print(stats(alone, "no twin"))
        if unk_rank:
            print("   (%d trades with a missing creation time: dropped unless an earlier twin is known)" % unk_rank)
        X = wins[-1]
        det = [(p, S, v, t) for p, S, v, t in tw if t[0][X] or t[1]]
        if det:
            print("  trades flagged (past %g min or live):" % X)
            for p, S, v, t in sorted(det, key=lambda d: d[0]["mig_bt"]):
                nm, sy = names.get(p["mint"], ("", ""))
                print("      %s %s %-16s past %d live %d  %+6.1f%%" % (
                    time.strftime("%m-%d %H:%M", time.gmtime(p["mig_bt"])), p["mint"][:8], (nm or sy)[:16],
                    len(t[0][X]), len(t[1]), v / S * 100))
        print()


def rug_feats(p: dict, cap: float, watch: float):
    """Jerome's 12-20 rug signs at the ride entry (first trade leaving <= cap SOL): the buy that brought the curve
    into the watch window (from how far out, to how much left, SOL it took), holders, trades / buyers in the last
    60 s, time since the previous trade."""
    tr = p["trades"]
    left = [REAL_END - real_sol_from_ata(r[5]) for r in tr]
    i = next((k for k, v in enumerate(left) if v <= cap), None)
    j = next((k for k, v in enumerate(left) if v <= watch), None)
    if i is None or j is None:
        return None
    f = features(p, cap) or {}
    frm = left[j - 1] if j > 0 else REAL_END
    s_i = tr[i][1]
    act = {w: len({r[1] for r in tr[:i + 1] if r[1] is not None and s_i is not None and s_i - w < r[1] <= s_i})
           for w in (10, 25, 100)}                           # dip-runner style: slots with a trade in the last w
    return {"act10": act[10], "act25": act[25], "act100": act[100],"jump_from": round(frm, 3), "jump_to": round(left[j], 3), "jump_sol": round(frm - left[j], 3),
            "one_jump": int(frm > watch and left[j] <= cap + 1.0),
            "holders": f.get("holders"), "tr_60": f.get("tr_60"), "buyers_60": f.get("buyers_60"),
            "tr_300": f.get("tr_300"), "buyers_300": f.get("buyers_300"), "uniq_buyers": f.get("uniq_buyers"),
            "n_trades": f.get("n_trades"),
            "top10": f.get("top10"), "top1": f.get("top1"), "age_s": f.get("age_s"),
            "gap_prev_s": tr[i][0] - tr[i - 1][0] if i > 0 else None, "win_s": tr[i][0] - tr[j][0]}


def rug_gates():
    gates = []
    def mn(k, c):         # minimum-count gate: skip when the count is at or under c (missing = not skipped)
        return ("%s <= %d" % (k, c), lambda f, k=k, c=c: f[k] is not None and f[k] <= c)
    for c in (5, 8, 10, 15, 20, 30, 50, 75):
        gates.append(mn("holders", c))
    for c in (20, 40, 75, 100, 150):
        gates.append(mn("uniq_buyers", c))
    for c in (50, 100, 200, 400):
        gates.append(mn("n_trades", c))
    for k, cs in (("act10", (1, 2, 3)), ("act25", (1, 2, 4, 6)), ("act100", (2, 5, 10, 20))):
        for c in cs:
            gates.append(mn(k, c))
    for c in (3, 5, 10, 20, 40):
        gates.append(mn("tr_300", c))
        gates.append(mn("buyers_300", c))
    for c in (0, 1, 2, 3, 5):
        gates.append(("tr_60 <= %d" % c, lambda f, c=c: f["tr_60"] is not None and f["tr_60"] <= c))
        gates.append(("buyers_60 <= %d" % c, lambda f, c=c: f["buyers_60"] is not None and f["buyers_60"] <= c))
    for c in (2, 3, 5, 8):
        gates.append(("jump_sol >= %g" % c, lambda f, c=c: f["jump_sol"] >= c))
    gates.append(("one jump into cap+1", lambda f: f["one_jump"] == 1))
    for c in (0.3, 0.5):
        gates.append(("top10 >= %g" % c, lambda f, c=c: f["top10"] is not None and f["top10"] >= c))
    for J in (3, 5):
        for H in (10, 20, 30):
            for T in (1, 3):
                gates.append(("jump>=%d & holders<=%d & tr_60<=%d" % (J, H, T),
                              lambda f, J=J, H=H, T=T: f["jump_sol"] >= J and f["holders"] is not None
                              and f["holders"] <= H and f["tr_60"] is not None and f["tr_60"] <= T))
    for H in (10, 20):
        for T in (1, 3):
            gates.append(("2 of 3 (jump>=5, hold<=%d, tr60<=%d)" % (H, T),
                          lambda f, H=H, T=T: (f["jump_sol"] >= 5) + (f["holders"] is not None and f["holders"] <= H)
                          + (f["tr_60"] is not None and f["tr_60"] <= T) >= 2))
    return gates


def rug_check_case(a, rpc_cls=None):
    """Jerome's live rug: the newest losing trade (true_net_sol < 0, or --check-mint) in the sniper's
    grad-ride.jsonl. Its curve history is fetched (main key, ~10 credits per 100 txs) and cut at each cap."""
    rows = [r for r in read_jsonl(a.check) if r.get("mint") and r.get("curve")]
    if a.check_mint:
        rows = [r for r in rows if r["mint"].startswith(a.check_mint)]
    else:
        rows = [r for r in rows if (r.get("true_net_sol") or 0) < 0 or (r.get("net_pct") or 0) < 0]
    if not rows:
        print("check case: no matching row with mint + curve in %s" % a.check)
        return None
    r = rows[-1]
    mint, curve = r["mint"], r["curve"]
    rpc = (rpc_cls or RPC)(a.rps, a.max_credits)
    trades, reached, creator, created, pages = fetch_curve(rpc, curve, mint, int(time.time()), a.curve_pages)
    wallets, widx, out = [], {}, []
    for t in trades:
        if t[2] not in widx:
            widx[t[2]] = len(wallets)
            wallets.append(t[2])
        out.append([t[0], t[1], widx[t[2]], t[3], t[4], t[5]])
    print("CHECK CASE: %s kind %s exit %s true_net %s SOL, curve %s, %d curve trades, history %s, %d credits\n" % (
        mint, r.get("kind"), r.get("exit"), r.get("true_net_sol"), curve[:8], len(out),
        "complete" if reached else "CUT", rpc.credits))
    return {"mint": mint, "trades": out, "wallets": wallets, "creator": creator, "created_bt": created,
            "reached_start": reached, "curve_flags": None, "mig_bt": int(time.time())}


def cmd_rugsign(a) -> None:
    """12-20 Jerome after a -58% rug at cap 3.2: the curve came from outside the watch list to ~4 SOL left in one
    buy, ~8 holders, ~1 tx in the last minute. Score skip gates on those signs against the live ride set (COMPLETE,
    no-big, rts, live exit rule): what each removes, what it costs, both time halves, a pick-on-one-half check and a
    shuffle control (same number of trades removed at random)."""
    import random
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    evs = {r["pool"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)}
    scale = max(len(evs) / len(raw), 1.0) if evs else 1.0
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    rng = random.Random(a.seed)
    print("RUGSIGN: ride COMPLETE, no-big, rts <= %.2f, hold %d s, SL %s (from %g s), TP %s, trail %s, watch window "
          "%g SOL left. Sample %d pools over %.1f d (x%.2f to live). Rug = net <= -%g%%. Gate = SKIP the trade when "
          "it matches. dSOL/d = live SOL per day the skip adds (+ = filter pays). p = share of %d random skips of the "
          "same size that do as well or better (low = real).\n" % (
              a.rts, a.hold, a.sl or "off", a.sl_delay, a.tp or "off", a.trail or "off", a.watch, len(raw), days,
              scale, a.rug_pct, a.sims))
    case = rug_check_case(a) if a.check else None

    def line(rows, label):
        if not rows:
            return "   %-30s n   0" % label
        pc = [v / S * 100 for _p, S, v, _f in rows]
        h = [[v / S * 100 for p, S, v, _f in rows if (p["mig_bt"] >= mid_bt) == k] for k in (0, 1)]
        m = lambda xs: "%+6.1f" % statistics.mean(xs) if xs else "   n/a"
        return ("   %-30s n %3d mean %+6.1f%% med %+6.1f%% rugs %2d SOL %+7.3f | h1 %s (n %d) h2 %s (n %d)" % (
            label, len(rows), statistics.mean(pc), statistics.median(pc),
            sum(1 for v in pc if v <= -a.rug_pct), sum(v for _p, _S, v, _f in rows), m(h[0]), len(h[0]),
            m(h[1]), len(h[1])))

    for cap in [float(x) for x in a.caps.split(",")]:
        rows = []
        for p, S, v in ride_trades(raw, cap, a):
            f = rug_feats(p, cap, a.watch)
            if f is not None:
                rows.append((p, S, v, f))
        print("== CAP %.1f SOL: %d trades" % (cap, len(rows)))
        cf = rug_feats(case, cap, a.watch) if case else None
        if case:
            print("  check case at this cap: %s" % (" ".join("%s %s" % (k, v) for k, v in cf.items()) if cf else
                                                     "never inside the cap before completion"))
        if not rows:
            continue
        print(line(rows, "all"))
        rugs = [r for r in rows if r[2] / r[1] * 100 <= -a.rug_pct]
        print("  rugs vs rest, feature medians (holders / top10 need full history: missing for %d trades):" % sum(
            1 for r in rows if r[3]["holders"] is None))
        for k in ("jump_from", "jump_to", "jump_sol", "one_jump", "holders", "tr_60", "buyers_60", "tr_300",
                  "buyers_300", "uniq_buyers", "n_trades", "act10", "act25", "act100", "top10", "top1",
                  "gap_prev_s", "win_s", "age_s"):
            md = lambda rr: (lambda xs: "%10.3f" % statistics.median(xs) if xs else "       n/a")(
                [r[3][k] for r in rr if r[3][k] is not None])
            print("      %-11s rugs %s   rest %s" % (k, md(rugs), md([r for r in rows if r not in rugs])))
        if rugs:
            print("  the rugs:")
            for p, S, v, f in sorted(rugs, key=lambda r: r[2] / r[1])[:30]:
                print("      %s %s %+6.1f%%  from %5.1f -> %4.2f left (%5.2f SOL buy)  holders %s  tr_60 %s  buyers_60 %s"
                      "  gap %ss" % (time.strftime("%m-%d %H:%M", time.gmtime(p["mig_bt"])), p["mint"][:8],
                                     v / S * 100, f["jump_from"], f["jump_to"], f["jump_sol"], f["holders"],
                                     f["tr_60"], f["buyers_60"], f["gap_prev_s"]))
        tot = [r[2] for r in rows]

        def shuffle_p(n_skip, kept_sum):
            if n_skip == 0 or n_skip >= len(rows):
                return None
            better = 0
            for _ in range(a.sims):
                idx = set(rng.sample(range(len(rows)), n_skip))
                if sum(v for k, v in enumerate(tot) if k not in idx) >= kept_sum - 1e-12:
                    better += 1
            return better / a.sims

        gates = rug_gates()
        print("  gates (skip when true):")
        print("      %-36s %4s %4s %8s %8s %7s %7s %7s %6s %5s" % ("gate", "skip", "rugs", "skipSOL", "dSOL/d",
                                                                    "keptMn", "h1 d", "h2 d", "p", "case"))
        res = []
        for name, g in gates:
            sk = [r for r in rows if g(r[3])]
            kept = [r for r in rows if not g(r[3])]
            ks = sum(r[2] for r in kept)
            hd = []
            for k in (0, 1):
                hd.append(-sum(r[2] for r in sk if (r[0]["mig_bt"] >= mid_bt) == k))
            pv = shuffle_p(len(sk), ks)
            kpc = statistics.mean(r[2] / r[1] * 100 for r in kept) if kept else 0.0
            res.append((name, g, sk, hd))
            print("      %-36s %4d %4d %+8.3f %+8.3f %+6.1f%% %+7.3f %+7.3f %6s %5s" % (
                name, len(sk), sum(1 for r in sk if r in rugs), sum(r[2] for r in sk),
                -sum(r[2] for r in sk) / days * scale, kpc, hd[0], hd[1], "%.3f" % pv if pv is not None else "-",
                ("BLOCK" if g(cf) else "pass") if cf else "-"))
        # pick on one half, score on the other
        for tr_h, te_h in ((0, 1), (1, 0)):
            cand = [r for r in res if len([x for x in r[2] if (x[0]["mig_bt"] >= mid_bt) == tr_h]) >= a.min_skip]
            if not cand:
                print("  pick on h%d: no gate skips >= %d trades there" % (tr_h + 1, a.min_skip))
                continue
            best = max(cand, key=lambda r: r[3][tr_h])
            print("  pick on h%d -> '%s' (h%d dSOL %+.3f) scored on h%d: dSOL %+.3f" % (
                tr_h + 1, best[0], tr_h + 1, best[3][tr_h], te_h + 1, best[3][te_h]))
        print()


def comp_feats(p: dict, hold: int):
    """12-20 (Jerome: 'we're just replacing the completion buy someone else would have made, unless those completion
    buys came from insiders'; and 'do pools run when no outside money comes in?'): who completed the curve, and who
    bought / sold in the pool in the first `hold` s after the migration (first ~100 pool txs, payer = fee payer,
    matched to curve wallets by its first 12 chars). None without a completing curve trade."""
    tr, W = p["trades"], p["wallets"]
    ci = next((k for k, r in enumerate(tr) if REAL_END - real_sol_from_ata(r[5]) <= 0.005), None)
    if ci is None:
        return None
    cr = tr[ci]
    comp = W[cr[2]]
    hold_tok = {}
    for r in tr[:ci + 1]:
        hold_tok[r[2]] = hold_tok.get(r[2], 0.0) + r[4]
    ranked = sorted((w for w, v in hold_tok.items() if v > 1.0), key=lambda w: -hold_tok[w])
    top10 = {W[w][:12] for w in ranked[:10]}
    holders = {W[w][:12] for w in ranked}
    prior = {r[2] for r in tr[:ci] if r[3] > 0}
    creator = (p.get("creator") or "")[:12]
    cranker = (p.get("cranker") or "")[:12]
    if p.get("reached_start") and comp == p.get("creator"):
        cls = "creator"
    elif comp[:12] == cranker:
        cls = "completer = cranker"
    elif cr[2] in prior and comp[:12] in top10:
        cls = "prior buyer, top10"
    elif cr[2] in prior:
        cls = "prior buyer"
    elif p.get("reached_start"):
        cls = "fresh wallet"
    else:
        cls = "fresh? (history cut)"

    def who(pay):
        if pay == comp[:12]:
            return "completer"
        if creator and pay == creator:
            return "creator"
        if pay in top10:
            return "top10 holder"
        if pay in holders:
            return "other holder"
        if pay == cranker:
            return "cranker"
        return "new (not on curve)"
    flow = {}
    early = [e for e in (p.get("early") or []) if e[0] <= p["mig_bt"] + hold and e[3] is not None]
    for e in early:
        if e[1] == p["mig_slot"] and e[2] == cranker:
            continue                                   # the migration tx itself
        side = "buy" if e[3] > 0 else "sell"
        k = (side, who(e[2]))
        flow[k] = flow.get(k, 0.0) + abs(e[3])
    covered = bool(p.get("early")) and p["early"][-1][0] >= p["mig_bt"] + hold
    return {"cls": cls, "comp_sol": cr[3], "comp_gap_s": cr[0] - tr[ci - 1][0] if ci else None,
            "comp_rank": (ranked.index(cr[2]) + 1) if cr[2] in ranked else None, "flow": flow, "covered": covered,
            "comp_sold": flow.get(("sell", "completer"), 0.0), "comp_bought": flow.get(("buy", "completer"), 0.0),
            "new_in": flow.get(("buy", "new (not on curve)"), 0.0),
            "holder_out": sum(v for (sd, w), v in flow.items() if sd == "sell" and w != "new (not on curve)")}


def cmd_completer(a) -> None:
    """12-20 live trades: 3 trail stops, each one 7-10% sell between two reads 2-24 s after the migration. Jerome:
    is our completing buy the outside money that triggers holders to dump (handmade pools), or do we just replace
    a completion buy someone else made (and those made money), unless those completers were insiders? On the study's
    live ride set (same rules as drawdown / rugsign): P&L split by who completed, completion size, whether the
    completer traded in the pool in the hold, new money in, holder selling; and who sold in the losers."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    print("COMPLETER: ride COMPLETE, no-big, rts <= %.2f, top10 < %s, hold %d s, SL %s from %g s, trail %s. Study "
          "prices US as the completer (we buy the remainder), but the pool flow after the migration is the real one, "
          "made with the REAL completer's buy in. Pool flow = first ~100 pool txs (rows marked partial when they end "
          "before +hold), payer matched to curve wallets by the first 12 chars of the fee payer.\n" % (
              a.rts, a.max_top10 or "off", a.hold, a.sl or "off", a.sl_delay, a.trail or "off"))

    def line(rows, label):
        if not rows:
            return "   %-34s n   0" % label
        pc = [v / S * 100 for _p, S, v, _f in rows]
        h = [[v / S * 100 for p, S, v, _f in rows if (p["mig_bt"] >= mid_bt) == k] for k in (0, 1)]
        m = lambda xs: "%+6.1f" % statistics.mean(xs) if xs else "   n/a"
        return ("   %-34s n %3d mean %+6.1f%% med %+6.1f%% win %3.0f%% SOL %+7.3f | h1 %s (n %d) h2 %s (n %d)" % (
            label, len(rows), statistics.mean(pc), statistics.median(pc), 100 * sum(1 for v in pc if v > 0) / len(pc),
            sum(v for _p, _S, v, _f in rows), m(h[0]), len(h[0]), m(h[1]), len(h[1])))

    def bucket(rows, key, cuts, unit):
        out = []
        for lo, hi in zip(cuts[:-1], cuts[1:]):
            sel = [r for r in rows if lo <= key(r) < hi]
            out.append(line(sel, "%s %g..%g" % (unit, lo, hi) if hi < 1e9 else "%s >= %g" % (unit, lo)))
        return out

    for cap in [float(x) for x in a.caps.split(",")]:
        rows = []
        for p, S, v in ride_trades(raw, cap, a):
            f = comp_feats(p, a.hold)
            if f is not None:
                rows.append((p, S, v, f))
        cov = [r for r in rows if r[3]["covered"]]
        print("== CAP %.1f SOL: %d trades (%d with pool flow covering the hold)" % (cap, len(rows), len(cov)))
        if not rows:
            continue
        print(line(rows, "all"))
        print("  by WHO COMPLETED the curve:")
        for c in ("creator", "completer = cranker", "prior buyer, top10", "prior buyer", "fresh wallet",
                  "fresh? (history cut)"):
            sel = [r for r in rows if r[3]["cls"] == c]
            if sel:
                print(line(sel, c))
        print("  by completion buy SOL:")
        for ln in bucket(rows, lambda r: r[3]["comp_sol"], [0, 0.5, 1.5, 3, 6, 1e9], "SOL"):
            print(ln)
        print("  completer in the pool within %d s (covered rows):" % a.hold)
        print(line([r for r in cov if r[3]["comp_sold"] > 0], "completer SOLD"))
        print(line([r for r in cov if r[3]["comp_bought"] > 0 and not r[3]["comp_sold"]], "completer bought more"))
        print(line([r for r in cov if not r[3]["comp_sold"] and not r[3]["comp_bought"]], "completer did nothing"))
        print("  NEW money in (pool buys by wallets never on the curve) within %d s (covered rows):" % a.hold)
        for ln in bucket(cov, lambda r: r[3]["new_in"], [0, 1e-9, 2, 5, 15, 1e9], "SOL"):
            print(ln.replace("SOL 0..1e-09", "none   "))
        print("  curve HOLDERS selling (completer, creator, top10, others) within %d s (covered rows):" % a.hold)
        for ln in bucket(cov, lambda r: r[3]["holder_out"], [0, 1e-9, 2, 5, 15, 1e9], "SOL"):
            print(ln.replace("SOL 0..1e-09", "none   "))
        for lab, sel in (("ALL covered", cov),
                         ("WINNERS (net > 0)", [r for r in cov if r[2] > 0]),
                         ("LOSERS (net <= -8%)", [r for r in cov if r[2] / r[1] * 100 <= -8])):
            tot = {}
            for r in sel:
                for k, v in r[3]["flow"].items():
                    tot[k] = tot.get(k, 0.0) + v
            for sd in ("sell", "buy"):
                s_all = sum(v for (x, _w), v in tot.items() if x == sd)
                parts = sorted(((w, v) for (x, w), v in tot.items() if x == sd), key=lambda t: -t[1])
                print("  %-20s %-4s %8.2f SOL (per trade %.2f): %s" % (
                    lab, sd, s_all, s_all / max(len(sel), 1),
                    ", ".join("%s %.0f%%" % (w, 100 * v / s_all) for w, v in parts) if s_all else "-"))
        if a.dump:
            print("  losers <= -8%:")
            for p, S, v, f in sorted([r for r in cov if r[2] / r[1] * 100 <= -8], key=lambda r: r[2] / r[1])[:20]:
                print("    %s %+6.1f%% completer %s %.2f SOL | %s" % (
                    p["pool"][:8], v / S * 100, f["cls"], f["comp_sol"],
                    ", ".join("%s %s %.2f" % (sd, w, x) for (sd, w), x in sorted(f["flow"].items(), key=lambda t: -t[1]))))
        print()


def speed_feats(p: dict, cap: float, starts):
    """12-20 (Jerome: 'missing the good ones, hitting the bad ones'; Akame / OUINON came in fast and were skipped
    because the live history wasn't loaded): per ride trade, seconds from the first curve trade with <= X SOL left
    (X = live GRAD_RTS_START_SOL candidates) to the first trade inside the cap window (= our trigger), the SOL left
    just before that, and the curve's successful trades up to the trigger (history size)."""
    tr = p["trades"]
    lefts = [REAL_END - real_sol_from_ata(r[5]) for r in tr]
    i = next((k for k, v in enumerate(lefts) if v <= cap), None)
    if i is None:
        return None
    out = {"t_cap": tr[i][0], "n_hist": i + 1, "jump_from": lefts[i - 1] if i > 0 else REAL_END}
    for X in starts:
        j = next((k for k, v in enumerate(lefts) if v <= X), None)
        out["dt%g" % X] = (tr[i][0] - tr[j][0]) if j is not None else None
    return out


def cmd_speed(a) -> None:
    """Split the live ride set by how fast the curve ran from X SOL left into the cap window, and score the subset
    the live sniper could have reached (history loaded before the trigger) vs the one it skips."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    starts = [float(x) for x in a.starts.split(",")]
    print("SPEED: ride COMPLETE, no-big, rts <= %.2f, top10 < %s, hold %d s, SL %s from %g s, trail %s. dtX = s from "
          "the first curve trade with <= X SOL left to our trigger (first trade inside the cap). Live loads history "
          "from the first WS push <= GRAD_RTS_START_SOL; load model = %.1f s + successful trades x %.0f txs / %.0f "
          "txs/s (12-20 OUINON: 4,530 txs / 199 trades in 1.3 s). blockTime is whole seconds.\n" % (
              a.rts, a.max_top10 or "off", a.hold, a.sl or "off", a.sl_delay, a.trail or "off",
              a.load_base_s, a.txs_per_trade, a.load_rate))

    def line(rows, label):
        if not rows:
            return "   %-40s n   0" % label
        pc = [v / S * 100 for _p, S, v, _f in rows]
        h = [[v / S * 100 for p, S, v, _f in rows if (p["mig_bt"] >= mid_bt) == k] for k in (0, 1)]
        m = lambda xs: "%+6.1f" % statistics.mean(xs) if xs else "   n/a"
        return ("   %-40s n %3d mean %+6.1f%% med %+6.1f%% win %3.0f%% SOL %+7.3f | h1 %s (n %d) h2 %s (n %d)" % (
            label, len(rows), statistics.mean(pc), statistics.median(pc), 100 * sum(1 for v in pc if v > 0) / len(pc),
            sum(v for _p, _S, v, _f in rows), m(h[0]), len(h[0]), m(h[1]), len(h[1])))

    a2 = argparse.Namespace(**vars(a))
    a2.max_top10 = 0.0                      # top10 applied below, so its unknown rows can be shown apart
    for cap in [float(x) for x in a.caps.split(",")]:
        rows = []
        for p, S, v in ride_trades(raw, cap, a2):
            w = window_rows(p, cap, a)
            f = speed_feats(p, cap, starts)
            if w is None or f is None:
                continue
            f["top10"] = w[0].get("top10")
            rows.append((p, S, v, f))
        cut10 = a.max_top10 or 0
        unk = [r for r in rows if cut10 and r[3]["top10"] is None]
        rows = [r for r in rows if not (cut10 and r[3]["top10"] is not None and r[3]["top10"] >= cut10)]
        known = [r for r in rows if r not in unk]
        print("== CAP %.1f SOL: %d trades after the gates (%d with top10 unknown in the study = page-capped history; "
              "live skips those)" % (cap, len(rows), len(unk)))
        print(line(rows, "all (study keeps top10-unknown)"))
        print(line(known, "top10 known only"))
        print(line(unk, "top10 unknown only (live skips)"))
        for X in starts:
            k = "dt%g" % X
            print("  by s from <= %g SOL left to the trigger:" % X)
            for lo, hi in ((-1, 1), (1, 3), (3, 10), (10, 30), (30, 120), (120, 1e9)):
                sel = [r for r in rows if r[3][k] is not None and lo < r[3][k] <= hi]
                print(line(sel, "%s s" % ("<= 1" if lo < 0 else ("> %g" % lo if hi > 1e8 else "%g..%g" % (lo, hi)))))
            print(line([r for r in rows if r[3][k] is None], "never seen at <= %g (jumped)" % X))
            print("  LIVE REACHABLE at GRAD_RTS_START_SOL %g (load done before the trigger, top10 known):" % X)
            ok, miss = [], []
            for r in rows:
                f = r[3]
                load = a.load_base_s + f["n_hist"] * a.txs_per_trade / a.load_rate
                (ok if f[k] is not None and f[k] >= load and f["top10"] is not None else miss).append(r)
            print(line(ok, "reachable"))
            print(line(miss, "missed (fast / jumped / capped)"))
        print("  SOL left just before the trade that entered the cap window:")
        for lo, hi in ((0, 10), (10, 20), (20, 40), (40, 1e9)):
            sel = [r for r in rows if lo <= r[3]["jump_from"] < hi]
            print(line(sel, "from %g..%g SOL" % (lo, hi) if hi < 1e8 else "from >= %g SOL" % lo))
        print()


RIVAL = "38nrHYJxR5JXG2gRReAaPLZvTEY4dacYUFt2SoG1anKG"


def _entry_idx(p: dict, cap: float, a):
    """Index of the ride entry trade (window_rows' rule: end of the slot that first left <= cap), or None."""
    tr = p["trades"]
    i = next((k for k, r in enumerate(tr) if REAL_END - real_sol_from_ata(r[5]) <= cap), None)
    if i is None:
        return None
    if not getattr(a, "same_slot", False):
        while i + 1 < len(tr) and tr[i + 1][1] == tr[i][1]:
            i += 1
    return i


def rival_info(p: dict, rival: str) -> dict:
    """What the rival wallet did on one curve + its pool: completed it?, curve trades / SOL, pool buys / sells in the
    first ~100 pool txs (payer = first 12 chars), seconds from completion to its first pool sell."""
    tr, W = p["trades"], p["wallets"]
    ri = W.index(rival) if rival in W else None
    ci = next((k for k, r in enumerate(tr) if REAL_END - real_sol_from_ata(r[5]) <= 0.005), None)
    comp = ci is not None and ri is not None and tr[ci][2] == ri
    mine = [r for r in tr if ri is not None and r[2] == ri]
    early = [e for e in (p.get("early") or []) if e[2] == rival[:12] and e[3] is not None]
    sells = [e for e in early if e[3] < 0]
    t_c = tr[ci][0] if ci is not None else p["mig_bt"]
    bund = ci is not None and p.get("mig_slot") is not None and tr[ci][1] == p["mig_slot"]
    return {"comp": comp, "ri": ri, "bundled": bund, "comp_slot": tr[ci][1] if ci is not None else None, "curve_n": len(mine), "curve_buy": sum(r[3] for r in mine if r[3] > 0),
            "curve_sell": -sum(r[3] for r in mine if r[3] < 0), "comp_sol": tr[ci][3] if comp else None,
            "comp_left": (REAL_END - real_sol_from_ata(tr[ci - 1][5])) if comp and ci else None,
            "pool_buy": sum(e[3] for e in early if e[3] > 0), "pool_sell": -sum(e[3] for e in sells),
            "sell_after_s": (sells[0][0] - t_c) if sells else None, "comp_bt": t_c}


def _auc(pos, neg):
    """Mann-Whitney AUC: P(pick value > pass value), ties half."""
    if not pos or not neg:
        return None
    allv = sorted([(v, 1) for v in pos] + [(v, 0) for v in neg])
    rank, i, rsum = 1, 0, 0.0
    while i < len(allv):
        j = i
        while j + 1 < len(allv) and allv[j + 1][0] == allv[i][0]:
            j += 1
        avg = (rank + rank + (j - i)) / 2.0
        rsum += avg * sum(1 for k in range(i, j + 1) if allv[k][1])
        rank += j - i + 1
        i = j + 1
    return (rsum - len(pos) * (len(pos) + 1) / 2.0) / (len(pos) * len(neg))


def _rule_pred(f, rule):
    """A pick rule (k, side, c): predicted pick when f[k] side c; missing = not a pick."""
    k, side, c = rule
    x = f.get(k)
    if not isinstance(x, (int, float)):
        return False
    return x <= c if side == "<=" else x >= c


def _youden(rows, pred):
    """rows (pick, f); pred(f) -> bool. TPR - FPR."""
    P = [r for r in rows if r[0]]
    N = [r for r in rows if not r[0]]
    if not P or not N:
        return -1.0
    return sum(1 for r in P if pred(r[1])) / len(P) - sum(1 for r in N if pred(r[1])) / len(N)


def _pick_rule(rows, keys, top=8):
    """Best single + best AND-pair (from the top singles) pick rule by Youden J on `rows` [(pick, f)]."""
    cands = _filt_rules([(None, None, None, f) for _p, f in rows], keys)
    sc = sorted(((_youden(rows, lambda f, r=r: _rule_pred(f, r)), r) for r in cands), key=lambda x: -x[0])
    if not sc:
        return None, None
    best1 = sc[0]
    tops = [r for _j, r in sc[:top]]
    best2 = None
    for i in range(len(tops)):
        for j in range(i + 1, len(tops)):
            if tops[i][0] == tops[j][0]:
                continue
            pr = (tops[i], tops[j])
            jv = _youden(rows, lambda f, pr=pr: _rule_pred(f, pr[0]) and _rule_pred(f, pr[1]))
            if best2 is None or jv > best2[0]:
                best2 = (jv, pr)
    return best1, best2


def cmd_rival(a) -> None:
    """12-21 Jerome ('yeah let's do that', after gradtarget: rival 38nrHYJx completed 27 filtered curves at model
    +12.5% / 26 winners while the 15 curves we landed without it priced -15.2%): on the d/ pool set (free, no RPC):
    (1) how often the rival is present at all and how it trades (completion size, pool sells, seconds to its first
    pool sell); (2) the live ride set at each --caps split into rival PICKS (it completed the curve) / it traded the
    curve but someone else completed / absent, with ride return per group; (3) picks priced as a pool buy BEHIND the
    rival after the migration (lag 1 / 2 slots, --rival-size SOL, live hold / SL / trail); (4) which entry features
    (knowable before completion) separate picks from passes (AUC); (5) a pick rule (single / AND-pair decile rule,
    Youden J) chosen on one half, scored on the other both ways: precision, recall, ride return kept vs dropped;
    shuffled-label control of the whole search. Failed curve txs are not in the data, so rival ATTEMPTS that lost
    are invisible (picks = completions only)."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    rival = a.rival
    evs = {r["pool"] for r in read_jsonl(os.path.join(a.dir, "events.jsonl")) if is_real(r, a)}
    scale = max(len(evs) / len(raw), 1.0) if evs else 1.0
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    info = {p["pool"]: rival_info(p, rival) for p in raw}
    comp = [p for p in raw if info[p["pool"]]["comp"]]
    trd = [p for p in raw if info[p["pool"]]["curve_n"] and not info[p["pool"]]["comp"]]
    print("RIVAL %s on %d fetched pools over %.1f d (x%.2f to live); half = before / after %s UTC. Live gates: rts <= "
          "%.2f (unknown skipped), top10 < %s, hold %d s, SL %s from +%g s, trail %s, TP %s, %s-read fill." % (
              rival, len(raw), days, scale, time.strftime("%m-%d %H:%M", time.gmtime(mid_bt)), a.rts,
              a.max_top10 or "off", a.hold, a.sl or "off", a.sl_delay, a.trail or "off", a.tp or "off", a.fill))
    print("\n== 1. PRESENCE (all fetched pools)")
    print("  completed the curve: %d (%.1f%%, %.1f/d live) | traded the curve, someone else completed: %d | absent: %d"
          % (len(comp), 100 * len(comp) / len(raw), len(comp) / days * scale, len(trd),
             len(raw) - len(comp) - len(trd)))
    by_day = {}
    for p in raw:
        d = time.strftime("%m-%d", time.gmtime(p["mig_bt"]))
        by_day.setdefault(d, [0, 0])
        by_day[d][0] += 1
        by_day[d][1] += int(info[p["pool"]]["comp"])
    print("  per UTC day (pools / rival completions): " + "  ".join("%s %d/%d" % (d, v[0], v[1])
                                                                     for d, v in sorted(by_day.items())))
    if comp:
        md = lambda xs: ("%.2f" % statistics.median(xs)) if xs else "n/a"
        ci = [info[p["pool"]] for p in comp]
        print("  its completions: buy SOL median %s (p10 %s, p90 %s); SOL left before it median %s; curve buys before "
              "the completion in %d of %d; sold in the pool (first ~100 pool txs) in %d of %d, pool sell SOL total "
              "%.2f, median %s s from completion to its first pool sell" % (
                  md([x["comp_sol"] for x in ci]), md(sorted(x["comp_sol"] for x in ci)[:max(1, len(ci) // 10)]),
                  md(sorted(x["comp_sol"] for x in ci)[-max(1, len(ci) // 10):]),
                  md([x["comp_left"] for x in ci if x["comp_left"] is not None]),
                  sum(1 for x in ci if x["curve_n"] > 1), len(ci), sum(1 for x in ci if x["pool_sell"] > 0), len(ci),
                  sum(x["pool_sell"] for x in ci), md([x["sell_after_s"] for x in ci if x["sell_after_s"] is not None])))

    pc = lambda rr: [r[1] / r[0] * 100 for r in rr]

    def summ(rr, label):
        if not rr:
            return "   %-34s n   0" % label
        h = [[r for r in rr if r[2] == k] for k in (0, 1)]
        m = lambda q: "%+6.1f%%" % statistics.mean(pc(q)) if q else "    n/a"
        return ("   %-34s n %3d (%5.1f/d live)  mean %+6.1f%%  med %+6.1f%%  win %3.0f%%  SOL %+7.3f (%+6.2f/d live)  "
                "h1 %s n %d | h2 %s n %d" % (
                    label, len(rr), len(rr) / days * scale, statistics.mean(pc(rr)), statistics.median(pc(rr)),
                    100 * sum(1 for x in pc(rr) if x > 0) / len(rr), sum(r[1] for r in rr),
                    sum(r[1] for r in rr) / days * scale, m(h[0]), len(h[0]), m(h[1]), len(h[1])))

    flist = lambda s: [float(x) for x in s.split(",") if x.strip()]
    creators = {}
    for p in raw:
        if p.get("creator"):
            creators.setdefault(p["creator"], []).append(p["mig_bt"])
    for cap in flist(a.caps):
        rows = []                                  # (S, net, half, group, f, p)
        for p in raw:
            r = _ride_one(p, cap, a, a.max_top10, feats=True)
            if r is None:
                continue
            S, net, f = r
            inf = info[p["pool"]]
            f = dict(f)
            sp = speed_feats(p, cap, (20, 40)) or {}
            for k in ("n_hist", "jump_from", "dt20", "dt40"):
                f[k] = sp.get(k)
            ei = _entry_idx(p, cap, a)
            ri = inf["ri"]
            pre = p["trades"][:ei + 1] if ei is not None else []
            f["rival_pre_n"] = sum(1 for x in pre if ri is not None and x[2] == ri)
            f["rival_pre_sol"] = sum(x[3] for x in pre if ri is not None and x[2] == ri)
            t_e = pre[-1][0] if pre else p["mig_bt"]
            f["creator_prev"] = sum(1 for t in creators.get(p.get("creator"), []) if t < t_e)
            # 12-21 coordinator / Jerome ('38nr wasn't getting curves ahead of us at cap 6'): who took it from us?
            # rival = 38nr completed; bundle = completed in the migration slot (crew / bundler); fast = another
            # wallet completed within --fast-s of our entry (sniper); else LEFT for us to complete.
            wait = inf["comp_bt"] - t_e
            f["wait_s"] = wait
            if inf["comp"]:
                grp = "rival"
            elif inf["bundled"]:
                grp = "bundle"
            elif wait <= a.fast_s:
                grp = "fast"
            else:
                grp = "left"
            f["rival_traded"] = int(inf["curve_n"] > 0)
            rows.append((S, net, int(p["mig_bt"] >= mid_bt), grp, f, p))
        print("\n== CAP %.1f: %d live ride trades (gates on)" % (cap, len(rows)))
        print("  2. RIDE RETURN by rival group (model = we complete it):")
        print(summ([(r[0], r[1], r[2]) for r in rows], "all"))
        print(summ([(r[0], r[1], r[2]) for r in rows if r[3] != "left"], "TAKEN by someone else first"))
        for g, lab in (("rival", "  38nr completed"), ("bundle", "  bundle (completed in mig slot)"),
                       ("fast", "  other wallet <= %g s after entry" % a.fast_s)):
            print(summ([(r[0], r[1], r[2]) for r in rows if r[3] == g], lab))
        print(summ([(r[0], r[1], r[2]) for r in rows if r[3] == "left"], "LEFT for us (> %g s)" % a.fast_s))
        print(summ([(r[0], r[1], r[2]) for r in rows if r[3] != "rival" and r[4]["rival_traded"]],
                   "38nr traded the curve, didn't complete"))
        for tag, lo in (("before 12-21 04:20 UTC", 0), ("from 12-21 04:20 UTC (live cap 6)", 1)):
            sub = [r for r in rows if (r[5]["mig_bt"] >= 1797826800) == bool(lo)]
            print("   %s: n %d, taken %d (38nr %d, bundle %d, fast %d), left %d" % (
                tag, len(sub), sum(1 for r in sub if r[3] != "left"), sum(1 for r in sub if r[3] == "rival"),
                sum(1 for r in sub if r[3] == "bundle"), sum(1 for r in sub if r[3] == "fast"),
                sum(1 for r in sub if r[3] == "left")))
        print("  3. BEHIND THE RIVAL: pool buy of %g SOL after the migration (first read in slot >= migration + lag), "
              "same hold / SL / trail:" % a.rival_size)
        for lag in (1, 2):
            for g, lab in (("rival", "38nr picks"), ("bundle", "bundles"), ("fast", "fast others"),
                           ("left", "left for us")):
                out = []
                for S, _n, h, grp, _f, p in rows:
                    if grp != g:
                        continue
                    pm = post_mig_path(p, a.rival_size, a.fee_bps, lag)
                    if not pm:
                        continue
                    path = pm[0]
                    i, kind = _exit_walk(path, a.rival_size, a.hold, a.sl, a.trail, a.sl_delay, a.tp)
                    if i is None:
                        continue
                    v = path[i][1]
                    if a.fill == "next" and kind != "hold" and i + 1 < len(path):
                        v = path[i + 1][1]
                    out.append((a.rival_size, v - a.rival_size - a.fixed, h))
                print(summ(out, "lag %d %s" % (lag, lab)))
        target = (lambda g: g == "rival") if a.rival_target == "rival" else (lambda g: g != "left")
        lab_rows = [(target(r[3]), r[4]) for r in rows]
        keys = sorted({k for _p, f in lab_rows for k, v in f.items() if isinstance(v, (int, float))
                       and not isinstance(v, bool) and k not in ("reachable", "wait_s", "rival_traded")})  # rival_traded spans the whole curve = look-ahead
        aucs = []
        for k in keys:
            pos = [f[k] for pk, f in lab_rows if pk and isinstance(f.get(k), (int, float))]
            neg = [f[k] for pk, f in lab_rows if not pk and isinstance(f.get(k), (int, float))]
            if len(pos) >= 3 and len(neg) >= 3:
                au = _auc(pos, neg)
                aucs.append((abs(au - 0.5), k, au, statistics.median(pos), statistics.median(neg), len(pos), len(neg)))
        aucs.sort(reverse=True)
        print("  4. [PICK = %s] FEATURES at entry, picks vs passes (AUC > 0.5 = picks higher; rival_pre_* = its own curve trades "
              "before our entry, knowable live):" % ("38nr completed" if a.rival_target == "rival" else "taken by someone else first"))
        for _d, k, au, mp, mn, npos, nneg in aucs[:a.top]:
            print("   %-22s AUC %.2f  median pick %10.4g  pass %10.4g  (n %d / %d)" % (k, au, mp, mn, npos, nneg))
        halves = [[r for r in rows if r[2] == k] for k in (0, 1)]
        if min(sum(1 for r in hv if target(r[3])) for hv in halves) < 3:
            print("  5. RULE: fewer than 3 picks in a half, skipped")
            continue
        print("  5. PICK RULE chosen on one half (Youden J), scored on the other:")
        rk = [k for _d, k, *_r in aucs[:20]]
        real_gain = []
        for tr_i, te_i in ((0, 1), (1, 0)):
            trn = [(target(r[3]), r[4]) for r in halves[tr_i]]
            b1, b2 = _pick_rule(trn, rk)
            for tag, best in (("single", b1), ("pair", b2)):
                if best is None:
                    continue
                jv, rule = best
                rules = rule if tag == "pair" else (rule,)
                pred = lambda f, rules=rules: all(_rule_pred(f, q) for q in rules)
                te = halves[te_i]
                kept = [r for r in te if pred(r[4])]
                drop = [r for r in te if not pred(r[4])]
                tp = sum(1 for r in kept if target(r[3]))
                npk = sum(1 for r in te if target(r[3]))
                mean = lambda q: statistics.mean(pc([(x[0], x[1]) for x in q])) if q else float("nan")
                print("   train h%d -> test h%d %-6s %-44s trainJ %.2f testJ %.2f | test kept n %d (picks %d of %d, "
                      "precision %.0f%%) mean %+.1f%% SOL %+.3f | dropped n %d mean %+.1f%% SOL %+.3f | all mean "
                      "%+.1f%%" % (tr_i + 1, te_i + 1, tag, " & ".join(fmt_rule(q) for q in rules), jv,
                                   _youden([(target(r[3]), r[4]) for r in te], pred), len(kept), tp, npk,
                                   100 * tp / len(kept) if kept else 0, mean(kept), sum(r[1] for r in kept),
                                   len(drop), mean(drop), sum(r[1] for r in drop), mean(te)))
                if tag == "single":
                    real_gain.append(sum(r[1] for r in kept) - sum(r[1] for r in te) * len(kept) / max(len(te), 1))
        rng = random.Random(a.seed)
        hits, n_sh = 0, 0
        for _s in range(a.shuffles):
            g = 0.0
            for tr_i, te_i in ((0, 1), (1, 0)):
                lab_tr = [target(r[3]) for r in halves[tr_i]]
                rng.shuffle(lab_tr)
                b1, _b2 = _pick_rule(list(zip(lab_tr, [r[4] for r in halves[tr_i]])), rk, top=0)
                if b1 is None:
                    continue
                te = halves[te_i]
                kept = [r for r in te if _rule_pred(r[4], b1[1])]
                g += sum(r[1] for r in kept) - sum(r[1] for r in te) * len(kept) / max(len(te), 1)
            n_sh += 1
            hits += int(g >= sum(real_gain))
        print("   shuffle control (single rule, pick labels shuffled within the train half, %d runs): SOL gain of kept "
              "over a same-size slice of the test half, real %+.3f, shuffles >= real %d of %d (p %.2f)" % (
                  a.shuffles, sum(real_gain), hits, n_sh, hits / max(n_sh, 1)))
        if a.rival_dump:
            print("  every trade (group, mint, rem SOL, net %, rts, top10, rival_pre_n, creator_prev, wait s):")
            for S, net, h, grp, f, p in sorted(rows, key=lambda r: r[5]["mig_bt"]):
                print("   %s %-7s %-10s rem %5.2f  %+7.1f%%  rts %s  top10 %s  pre %d  cprev %d  wait %.0f" % (
                    time.strftime("%m-%d %H:%M", time.gmtime(p["mig_bt"])), grp, p["mint"][:10], f.get("rem_sol") or 0,
                    net / S * 100, "%.2f" % f["round_trip_share"] if f.get("round_trip_share") is not None else "n/a",
                    "%.2f" % f["top10"] if f.get("top10") is not None else "n/a", f["rival_pre_n"], f["creator_prev"], f["wait_s"]))


def cheap_at(p: dict, cap: float, n_hold: int = 20):
    """12-26 Jerome (11 of the last 13 live coins skipped 'history capped', > 25,000 txs): 'just do the RTS for the
    same wallets' = a cheap gate from the N largest holders only. At the backtest's buy moment (same cut as features):
    full rts (wallets that bought AND sold / every wallet that traded), holder-only rts (of the n_hold largest net
    holders, the share that also sold on the curve; every positive holder bought), top1 / top10 from all holders and
    from the n_hold list (identical by construction: top10 needs only the 10 largest). None if not reachable or the
    history did not reach the curve's start."""
    tr = p.get("trades") or []
    if not tr or not p.get("reached_start"):
        return None
    cut = next((i for i, r in enumerate(tr) if REAL_END - real_sol_from_ata(r[5]) <= cap), None)
    if cut is None:
        return None
    reach = REAL_END - real_sol_from_ata(tr[cut][5]) > 0.005
    pre = tr[:cut + 1] if reach else tr[:cut]
    if not pre:
        return None
    hold, bought, sold = {}, set(), set()
    for r in pre:
        hold[r[2]] = hold.get(r[2], 0.0) + r[4]
        (bought if r[3] > 0 else sold).add(r[2])
    wallets = {r[2] for r in pre}
    rts = len(bought & sold) / max(len(wallets), 1)
    top = sorted(((v, w) for w, v in hold.items() if v > 1.0), reverse=True)
    topn = top[:n_hold]
    rts_h = sum(1 for _v, w in topn if w in bought and w in sold) / len(topn) if topn else None
    pos = [v for v, _w in top]
    posn = [v for v, _w in topn]
    return {"rts": rts, "rts_h": rts_h, "n_h": len(topn), "holders": len(top),
            "top1": pos[0] / SUPPLY if pos else 0.0, "top10": sum(pos[:10]) / SUPPLY,
            "top1_h": posn[0] / SUPPLY if posn else 0.0, "top10_h": sum(posn[:10]) / SUPPLY,
            "n_pre": len(pre), "n_life": len(tr)}


def _spearman(x, y):
    def rk(v):
        o = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(o):
            j = i
            while j + 1 < len(o) and v[o[j + 1]] == v[o[i]]:
                j += 1
            for k in range(i, j + 1):
                r[o[k]] = (i + j) / 2.0
            i = j + 1
        return r
    if len(x) < 3:
        return float("nan")
    rx, ry = rk(x), rk(y)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = (sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry)) ** 0.5
    return num / den if den else float("nan")


def cmd_rtscheap(a) -> None:
    """12-26 Jerome: 'just do the RTS for the same wallets' + 'run the two versions side by side against the backtest
    data and see how far off each other they are'. Per cap (live 3): FULL gate = rts (every wallet) <= --rts, top10 <
    --max-top10, top1 <= --max-top1; CHEAP gate = holder-only rts (--holder-n largest holders) <= L, top10 / top1 from
    those holders. Blocks: (1) busy bands (curve trades before the buy; live 'history capped' = > 25,000 txs); (2) gap
    rts_h - rts per band, rank agreement; (3) rts-only pass / skip agreement for every L, best L; (4) full gates on the
    ride candidate set (no-big, reachable entry, live exit) at L = --rts and the best L: both / full only / cheap only /
    neither with ride results, all and busy; (5) every disagreeing trade. Saved pools.jsonl only, no fetch."""
    raw = [p for p in latest_rows(read_jsonl(os.path.join(a.dir, "pools.jsonl"))).values() if p.get("trades")]
    raw.sort(key=lambda p: p["mig_bt"])
    if not raw:
        print("no pools")
        return
    flist = lambda s: [float(x) for x in s.split(",") if x.strip()]
    mid_bt = raw[len(raw) // 2]["mig_bt"]
    days = max((raw[-1]["mig_bt"] - raw[0]["mig_bt"]) / 86400, 1e-9)
    n_full = sum(1 for p in raw if p.get("reached_start"))
    print("RTS CHEAP vs FULL (saved backtest rows, no fetch). %d pools with trades over %.1f d, %d with full history "
          "(only those can give a full rts). Holder-only rts = of the %d largest net curve holders at the buy, the share "
          "that also SOLD on the curve. FULL gate: rts <= %.2f, top10 < %.2f, top1 <= %.2f. Live exit for results: hold "
          "%d s, SL %s from +%g s, trail %s, TP %s, fill at the %s read." % (
              len(raw), days, n_full, a.holder_n, a.rts, a.max_top10, a.max_top1, a.hold, a.sl or "off", a.sl_delay,
              a.trail or "off", a.tp or "off", "NEXT" if a.fill == "next" else "tripping"))
    print("  CAVEAT: holders here come from curve trades (one trader per tx, transfers unseen). Live reads token "
          "accounts, which see transfer holders and the extra buyers of multi-buyer txs; those are invisible here, so "
          "this measures the WALLET-SUBSET effect only, not the token-account vs trade-ledger effect.")
    bands = [(0, 2000), (2000, 5000), (5000, 10000), (10000, 25000), (25000, 10 ** 12)]
    blab = lambda lo, hi: ("%dk-%dk" % (lo // 1000, hi // 1000)) if hi < 10 ** 12 else ">%dk" % (lo // 1000)
    q = lambda v, f_: v[min(len(v) - 1, int(f_ * len(v)))]
    Ls = [round(0.025 * k, 3) for k in range(0, 41)]

    def net(S, path):
        i, kind = _exit_walk(path, S, a.hold, a.sl, a.trail, a.sl_delay, a.tp)
        if i is None:
            return None
        v = path[i][1]
        if a.fill == "next" and kind != "hold" and i + 1 < len(path):
            v = path[i + 1][1]
        return v - S - a.fixed, kind

    for cap in flist(a.caps):
        rows = []
        for p in raw:
            c = cheap_at(p, cap, a.holder_n)
            if c is None or c["rts_h"] is None:
                continue
            c["p"] = p
            c["h"] = int(p["mig_bt"] >= mid_bt)
            rows.append(c)
        print("\n== CAP %.1f SOL: %d pools with full history and a buy moment" % (cap, len(rows)))
        if not rows:
            continue
        busy = lambda c: c["n_pre"] >= a.busy_trades
        print("  (1) busy bands, curve trades before the buy (whole-life trades in brackets). Live skips 'history "
              "capped' above 25,000 txs; one trade ~ one successful tx here, failed txs are not saved, so live tx counts "
              "run higher:")
        for lo, hi in bands:
            nb = sum(1 for c in rows if lo <= c["n_pre"] < hi)
            nl = sum(1 for c in rows if lo <= c["n_life"] < hi)
            print("     %-9s %5d pools  (%5d by whole life)" % (blab(lo, hi), nb, nl))
        n25 = sum(1 for c in rows if c["n_pre"] >= 25000)
        if not n25:
            print("     NOTE: no backtest coin has > 25,000 trades before the buy; the busiest band below (>= %d) stands "
                  "in for the capped coins (max here %d trades)." % (a.busy_trades, max(c["n_pre"] for c in rows)))
        print("  (2) gap = holder-only rts - full rts: median, p10 / p90, mean |gap|, rank agreement (Spearman):")

        def gap_line(cc, label):
            if len(cc) < 2:
                return "     %-12s n %4d" % (label, len(cc))
            g = sorted(c["rts_h"] - c["rts"] for c in cc)
            rf = sorted(c["rts"] for c in cc)
            rh = sorted(c["rts_h"] for c in cc)
            return ("     %-12s n %4d  full med %.3f  holder med %.3f  gap med %+.3f  p10 %+.3f  p90 %+.3f  mean|gap| %.3f"
                    "  spearman %.2f" % (label, len(cc), statistics.median(rf), statistics.median(rh), statistics.median(g),
                                         q(g, 0.1), q(g, 0.9), statistics.mean(abs(x) for x in g),
                                         _spearman([c["rts"] for c in cc], [c["rts_h"] for c in cc])))
        print(gap_line(rows, "all"))
        for lo, hi in bands:
            print(gap_line([c for c in rows if lo <= c["n_pre"] < hi], blab(lo, hi)))
        print(gap_line([c for c in rows if busy(c)], "busy>=%d" % a.busy_trades))
        d10 = sum(1 for c in rows if abs(c["top10_h"] - c["top10"]) > 1e-9)
        d1 = sum(1 for c in rows if abs(c["top1_h"] - c["top1"]) > 1e-9)
        print("     top10 / top1 from the %d holders vs all holders: differ in %d / %d pools (0 expected: same ledger, "
              "top10 needs only the 10 largest)." % (a.holder_n, d10, d1))

        def agree_table(cc, label):
            fp = [c["rts"] <= a.rts for c in cc]
            best = None
            out = []
            for L in Ls:
                hp = [c["rts_h"] <= L for c in cc]
                ag = sum(1 for x, y in zip(fp, hp) if x == y) / len(cc)
                fo = sum(1 for x, y in zip(fp, hp) if x and not y)
                co = sum(1 for x, y in zip(fp, hp) if y and not x)
                out.append((L, sum(hp), ag, fo, co))
                if best is None or ag > best[2] + 1e-12:
                    best = out[-1]
            cnt = min(out, key=lambda r: (abs(r[1] - sum(fp)), -r[2]))
            print("  (3) rts only, %s (n %d): full rts <= %.2f passes %d. Holder-only rts <= L:" % (label, len(cc), a.rts, sum(fp)))
            for L, n, ag, fo, co in out:
                if L > a.l_max + 1e-9:
                    break
                mk = " <- best agreement" if (L, n) == best[:2] else ""
                mk += " <- same pass count" if (L, n) == cnt[:2] else ""
                print("     L %.3f  pass %4d  agree %5.1f%%  full-only %4d  holder-only %4d%s" % (L, n, 100 * ag, fo, co, mk))
            return best[0], cnt[0]
        bestL, cntL = agree_table(rows, "all pools")
        bb = [c for c in rows if busy(c)]
        if len(bb) >= 5:
            agree_table(bb, "busy >= %d trades" % a.busy_trades)

        cands = []
        for c in rows:
            p = c["p"]
            if not (p.get("marks") or {}).get(str(a.hold)):
                continue
            w = window_rows(p, cap, a)
            if w is None or w[1][1]["big_c"] >= a.big_sol:
                continue
            S = w[1][0]
            path = ride_path(p, S, a.fee_bps)
            if not path:
                continue
            o = net(S, path)
            if o is None:
                continue
            c["S"], c["net"], c["kind"] = S, o[0], o[1]
            cands.append(c)
        tops_ok = lambda c, t10, t1: c[t10] < a.max_top10 and c[t1] <= a.max_top1

        def grp_line(cc, label):
            if not cc:
                return "     %-24s n   0" % label
            x = [c["net"] / c["S"] * 100 for c in cc]
            h = [[c for c in cc if c["h"] == k] for k in (0, 1)]
            return ("     %-24s n %3d  mean %+6.1f%%  med %+6.1f%%  win %3.0f%%  SOL %+7.3f  h1 SOL %+.3f | h2 SOL %+.3f" % (
                label, len(cc), statistics.mean(x), statistics.median(x), 100 * sum(1 for v in x if v > 0) / len(cc),
                sum(c["net"] for c in cc), sum(c["net"] for c in h[0]), sum(c["net"] for c in h[1])))
        print("  (4) full gates on the ride candidate set (no-big, reachable entry, %d candidates):" % len(cands))
        for L in sorted({a.rts, bestL, cntL}):
            for lab, cc in (("all", cands), ("busy", [c for c in cands if busy(c)])):
                fullp = [c for c in cc if c["rts"] <= a.rts and tops_ok(c, "top10", "top1")]
                chp = [c for c in cc if c["rts_h"] <= L and tops_ok(c, "top10_h", "top1_h")]
                fs, cs = {id(c) for c in fullp}, {id(c) for c in chp}
                print("   holder-only L %.3f, %s (n %d): agree on %d of %d" % (
                    L, lab, len(cc), sum(1 for c in cc if (id(c) in fs) == (id(c) in cs)), len(cc)))
                print(grp_line(fullp, "FULL gate pass"))
                print(grp_line(chp, "CHEAP gate pass"))
                print(grp_line([c for c in cc if id(c) in fs and id(c) in cs], "both pass"))
                print(grp_line([c for c in cc if id(c) in fs and id(c) not in cs], "full only (cheap skips)"))
                print(grp_line([c for c in cc if id(c) in cs and id(c) not in fs], "cheap only (full skips)"))
        if a.cheap_dump:
            L = bestL
            print("  (5) disagreeing candidates at L %.3f: date, mint, trades before buy, full rts, holder rts, top10, "
                  "top1, net %%, exit, who passes" % L)
            for c in sorted(cands, key=lambda c: c["p"]["mig_bt"]):
                f_ = c["rts"] <= a.rts and tops_ok(c, "top10", "top1")
                h_ = c["rts_h"] <= L and tops_ok(c, "top10_h", "top1_h")
                if f_ != h_:
                    print("     %s %-10s tr %6d  rts %.3f  h%d %.3f  top10 %.3f  top1 %.3f  %+6.1f%% %-5s %s" % (
                        time.strftime("%m-%d %H:%M", time.gmtime(c["p"]["mig_bt"])), (c["p"].get("mint") or "")[:10],
                        c["n_pre"], c["rts"], a.holder_n, c["rts_h"], c["top10"], c["top1"], c["net"] / c["S"] * 100,
                        c["kind"], "FULL only" if f_ else "CHEAP only"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=("events", "fetch", "report", "windows", "sizing", "exits", "slgap", "drawdown", "names", "copycat", "rugsign", "completer", "speed", "trails", "filters", "rtssweep", "clusters", "reach", "retune", "bundled", "rival", "top1", "cover", "rtscheap"))
    ap.add_argument("--dir", default="gradfilter")
    ap.add_argument("--days", type=float, default=10.0)
    ap.add_argument("--authority", help="pump withdraw authority (default: read from pump Global byte 113)")
    ap.add_argument("--rps", type=float, default=8.0)
    ap.add_argument("--max-credits", type=int, default=300_000)
    ap.add_argument("--probe", type=int, default=0, help="fetch only the first N pools (cost / sanity check)")
    ap.add_argument("--curve-pages", type=int, default=1000,
                    help="curve history pages of 100 (10 credits each); 1000 = full history in practice")
    ap.add_argument("--partial-only", action="store_true", help="fetch only pools whose saved history was cut off")
    ap.add_argument("--all-legs", action="store_true", help="fetch: credit EVERY wallet in a curve tx (curve_trades, "
                    "12-23 parser fix; live grad_rts does NOT do this). Use a separate --dir: never mix with saved rows")
    ap.add_argument("--seed-lo", type=float, default=50.0)
    ap.add_argument("--seed-hi", type=float, default=100.0)
    ap.add_argument("--tok-lo", type=float, default=1.9e8)
    ap.add_argument("--tok-hi", type=float, default=2.2e8)
    ap.add_argument("--size", type=float, default=1.0, help="ride buy SOL (the last S SOL of the curve)")
    ap.add_argument("--cap", type=float, default=1.0, help="sniper fires with <= cap SOL left (GRAD_COMPLETE_MAX_SOL)")
    ap.add_argument("--hold", type=int, default=60, choices=MARKS)
    ap.add_argument("--sl", type=float, default=20.0, help="stop loss %% under cost, 0 = off")
    ap.add_argument("--fee-bps", type=float, default=125.0)
    ap.add_argument("--fixed", type=float, default=0.004, help="tips + tx fees per round trip, SOL")
    ap.add_argument("--big-sol", type=float, default=5.0)
    ap.add_argument("--min-n", type=int, default=30)
    ap.add_argument("--shuffles", type=int, default=20)
    ap.add_argument("--reachable-only", action="store_true")
    ap.add_argument("--no-big-only", action="store_true", help="features/rules on pools without a big buy in the "
                                                                "migration slot only")
    ap.add_argument("--dump", action="store_true")
    ap.add_argument("--windows", default="1,2,3,5,10", help="windows: SOL-left caps")
    ap.add_argument("--max-top10", type=float, default=0.0, help="ride set: skip when top 10 wallets hold >= this "
                    "share of supply at entry (live GRAD_RIDE_MAX_TOP10; 0 = off)")
    ap.add_argument("--rts", type=float, default=0.30, help="windows / sizing: round_trip_share cut (1 = off)")
    ap.add_argument("--grid", default="0.5:10:0.5", help="sizing: cap grid lo:hi:step SOL")
    ap.add_argument("--caps", default="1.5,3", help="exits: caps to grid (each its own trade set)")
    ap.add_argument("--starts", default="20,40", help="speed: GRAD_RTS_START_SOL candidates (SOL left)")
    ap.add_argument("--load-base-s", type=float, default=1.5, help="speed: fixed history load time (s)")
    ap.add_argument("--txs-per-trade", type=float, default=23.0, help="speed: curve txs per successful trade")
    ap.add_argument("--load-rate", type=float, default=3500.0, help="speed: history load txs per second")
    ap.add_argument("--holds", default="15,30,60,120,300,600", help="exits: holds, s after the migration")
    ap.add_argument("--sls", default="0,10,15,20,30", help="exits: stop loss %% (0 = off)")
    ap.add_argument("--tps", default="0,10,20,30,50", help="exits: take profit %% (0 = off)")
    ap.add_argument("--trails", default="0,10,20", help="exits: trailing stop %% off the peak (0 = off)")
    ap.add_argument("--show", default="", help="exits: cells to print at every cap, HOLD/SL/TP/TRAIL (0 = off), comma list, e.g. 30/15/0/10")
    ap.add_argument("--sl-delays", default="", help="exits: SL x delay table, comma list of s after the migration "
                                                     "before the SL is armed, e.g. 0,1,2,5,10,15 (empty = off)")
    ap.add_argument("--delay-at", default="30/10", help="exits: HOLD/TRAIL for the SL delay table")
    ap.add_argument("--ref-sl", type=float, default=20.0, help="exits: SL for the hold x TP matrix")
    ap.add_argument("--top", type=int, default=15)
    ap.add_argument("--trail-list", default="5,7.5,10,12.5,15,20,25,0", help="trails: trailing widths %% (0 = off)")
    ap.add_argument("--tp-list", default="", help="trails: sweep TP %% instead (0 = off) on top of --trail")
    ap.add_argument("--top10-also", type=float, default=0.5, help="trails: second block with the top-10 gate (0 = no)")
    ap.add_argument("--tp", type=float, default=0.0, help="drawdown: take profit %% (0 = off)")
    ap.add_argument("--trail", type=float, default=0.0, help="drawdown: trailing stop %% off the peak (0 = off)")
    ap.add_argument("--reserve", type=float, default=0.05, help="drawdown: SOL kept for fees / rent beside the buy")
    ap.add_argument("--margin", type=float, default=1.5, help="drawdown: wallet = buy + margin x p99 drawdown")
    ap.add_argument("--horizon-days", type=float, default=30.0, help="drawdown: simulated live days")
    ap.add_argument("--sims", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--sl-delay", type=float, default=0.0, help="drawdown / copycat: SL checked only from this many s "
                                                                 "after the migration")
    ap.add_argument("--rank-h", type=float, default=24.0, help="copycat: +-hours for the first-vs-later name rank")
    ap.add_argument("--copy-windows", default="10,30,60", help="copycat: +-minutes for a same-name graduation")
    ap.add_argument("--watch", type=float, default=10.0, help="rugsign: live watch window, SOL left")
    ap.add_argument("--rug-pct", type=float, default=40.0, help="rugsign: a trade at or below -this %% counts as a rug")
    ap.add_argument("--check", help="rugsign: sniper grad-ride.jsonl; newest losing trade = check case (fetched)")
    ap.add_argument("--check-mint", help="rugsign: mint prefix of the check case instead of the newest loser")
    ap.add_argument("--min-skip", type=int, default=3, help="rugsign: half-pick needs a gate skipping >= this many")
    ap.add_argument("--fill", choices=("next", "at"), default="next", help="filters: SL / trail fill at the NEXT read "
                    "after the trip (closer to live) or AT the tripping read")
    ap.add_argument("--filt-top", type=int, default=25, help="filters: rules listed")
    ap.add_argument("--filt-sims", type=int, default=200, help="filters: shuffled pick-and-score runs")
    ap.add_argument("--size-caps", default="6,8", help="filters: bigger caps for the size-up test ('' = off)")
    ap.add_argument("--size-top", type=int, default=5, help="filters: rules tried in the size-up test")
    ap.add_argument("--rts-list", default="0.25,0.30,0.35,0.40,0.45,0.50,1", help="rtssweep: rts max values (1 = off)")
    ap.add_argument("--bands", default="0.25-0.30,0.30-0.35,0.35-0.40,0.30-0.40,0.40-0.50,0.50-1",
                    help="rtssweep: rts bands shown on their own (lo < rts <= hi)")
    ap.add_argument("--rts-dump", type=float, default=0.40, help="rtssweep: list every trade with --rts < rts <= this")
    ap.add_argument("--same-slot", action="store_true", help="old entry (pre 12-21): first trade with <= cap left, even when that state only existed inside the completing slot (unreachable from a WS push)")
    ap.add_argument("--reach-dump", type=int, default=1, help="reach: list every same-slot (gap 0) trade (0 = off)")
    ap.add_argument("--top10-list", default="0.3,0.4,0.5,0.6,0", help="retune: top10 gate values (0 = off)")
    ap.add_argument("--cap-list", default="4,5,6,7,8", help="retune: caps for the cap sweep ('' = off)")
    ap.add_argument("--check-mints", default="7Fbis2Px,6vSin", help="clusters: mint prefixes printed as check cases")
    ap.add_argument("--crew", default="81miJpcp,AoYJAEAr,DnbG8GxY", help="bundled: crew wallet prefixes")
    ap.add_argument("--crew-sizes", default="2.986,3.484,3.583,4.777", help="bundled: crew fixed completing buys, SOL")
    ap.add_argument("--bund-size", type=float, default=1.0, help="bundled: main post-migration buy, SOL")
    ap.add_argument("--bund-hold", type=int, default=120, choices=MARKS, help="bundled: main hold, s")
    ap.add_argument("--bund-sl", type=float, default=15.0)
    ap.add_argument("--bund-trail", type=float, default=15.0)
    ap.add_argument("--bund-rts", default="0.35,0.30", help="bundled: rts max values for the gate rows (first = sweeps)")
    ap.add_argument("--bund-top10", type=float, default=0.5)
    ap.add_argument("--bund-lag", type=int, default=1, help="bundled: entry = first pool read in slot >= migration + this")
    ap.add_argument("--bund-sizes", default="0.25,0.5,1,2")
    ap.add_argument("--bund-holds", default="30,60,120,300")
    ap.add_argument("--bund-trails", default="10,15,20,0")
    ap.add_argument("--bund-cell", type=int, default=1, help="bundled: TESTER CELL block first = no-big bundles at "
                    "the main hold/SL/trail, first --bund-rts + --bund-top10, every --bund-sizes (0 = off)")
    ap.add_argument("--bund-dump", type=int, default=1, help="bundled: list every bundled trade (0 = off)")
    ap.add_argument("--rival", default=RIVAL, help="rival: wallet (full address)")
    ap.add_argument("--rival-size", type=float, default=1.0, help="rival: pool buy SOL behind the rival after the migration")
    ap.add_argument("--fast-s", type=float, default=2.0, help="rival: completed by another wallet within this many s of our entry = taken first")
    ap.add_argument("--rival-target", choices=("taken", "rival"), default="taken", help="rival: what the feature / rule search predicts: taken by anyone first, or 38nr only")
    ap.add_argument("--cov-list", default="0.95,0.9,0.8", help="cover: skip coverage < X values")
    ap.add_argument("--top1-list", default="0.05,0.10,0.15,0.20,0.25,0.30,0.40", help="top1: skip top1 >= X values")
    ap.add_argument("--corner", type=float, default=0.25, help="top1: corner = top1 >= this inside the base set")
    ap.add_argument("--shuffles-t1", type=int, default=1000, help="top1: shuffled-top1 control runs")
    ap.add_argument("--top1-dump", type=int, default=25, help="top1: list the base set's N highest top1 trades (0 = off)")
    ap.add_argument("--rival-dump", type=int, default=1, help="rival: list every ride trade with its group (0 = off)")
    ap.add_argument("--holder-n", type=int, default=20, help="rtscheap: holder-only rts from this many largest holders")
    ap.add_argument("--max-top1", type=float, default=0.10, help="rtscheap: gate skips top1 > this")
    ap.add_argument("--busy-trades", type=int, default=10000, help="rtscheap: busy = at least this many curve trades before the buy")
    ap.add_argument("--l-max", type=float, default=0.6, help="rtscheap: highest holder-only L printed")
    ap.add_argument("--cheap-dump", type=int, default=1, help="rtscheap: list disagreeing trades (0 = off)")
    a = ap.parse_args(argv)
    {"events": cmd_events, "fetch": cmd_fetch, "report": cmd_report, "windows": cmd_windows, "sizing": cmd_sizing,
     "exits": cmd_exits, "slgap": cmd_slgap, "drawdown": cmd_drawdown, "names": cmd_names, "copycat": cmd_copycat,
     "rugsign": cmd_rugsign, "completer": cmd_completer, "speed": cmd_speed, "trails": cmd_trails,
     "filters": cmd_filters, "rtssweep": cmd_rtssweep, "clusters": cmd_clusters, "reach": cmd_reach, "retune": cmd_retune, "bundled": cmd_bundled, "rival": cmd_rival, "top1": cmd_top1, "cover": cmd_cover, "rtscheap": cmd_rtscheap}[a.cmd](a)


if __name__ == "__main__":
    main()
