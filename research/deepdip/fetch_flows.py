"""Slot-level flows for the deeper-venue dip study (12-04, Jerome chose: fetch a Meteora DAMM v2 + Raydium sample).

Read only, stdlib only, no trading. Runs on Fly (supermeme) next to watch.db. Main Helius key only, read from the
HELIUS_API_KEY environment variable (already set on the machine), never the backup key.

    nohup nice -n 19 python fetch_flows.py --db /data/watch.db --outdir /data/deepdip/flows \
        --dexes meteora-damm-v2,raydium --max-pools 250 --max-credits 50000 > fetch.log 2>&1 &
    (rerun the same command with --resume after a stop or crash: finished pools are skipped)

Which pools: watch.db pools of those dexes created in the last --days, whose stored 5-min candles (first 25 h)
include at least one candle with a 20%+ fall from the open, and liquidity at 60 min >= --min-liq when known. No
upper liquidity cap. Pools are taken in a fixed hash order, so a capped run is a fair sample.

What is fetched: only a window around each dip candle ([open - --pre-s, close + --post-s], overlapping windows
merged), through Helius getTransactionsForAddress on the pool address (100 full txs per call, 10 credits). The dip
itself is inside the candle; the windows leave room for the 10 slots of pre-N activity and the 2-3 slot hold.

How a tx becomes a flows row (the same row shape as helius.launch_record, so `absmove_lead` reads it unchanged):
    [t - create_ts, slot, payer, d_meme, d_quote_in_SOL, meme_after, quote_after_in_SOL]
  * Vaults are found by TOKEN ACCOUNT, not by owner: Raydium AMM v4 / CPMM and Meteora DAMM v2 keep every pool's
    vaults under one shared authority, so an owner sum would mix pools. The meme vault is the meme-mint token account
    changed in the most txs; the quote vault is the SOL/USDC/USDT account with the same owner changed most often.
  * USDC/USDT pools are converted to SOL with watch.db's SOL price nearest the window, so the 20 SOL guard and the %
    of pool SOL sizing mean the same as on pumpswap.
  * Constant product or concentrated: on a constant-product pool a swap's price is sqrt(mid before x mid after).
    A pool where the median swap misses that by more than 5% is 'cl' (concentrated: the vault ratio is not the
    price). For a cl pool the row's meme_after is replaced by quote_after / (that tx's swap price), so the study's
    price (quote/meme) is the last traded price, while quote_after stays the real SOL in the vault (the rug guard).
  * LP moves: a withdrawal (both vaults fall) that takes >= --pull-frac of the SOL vault stays a pull (the study
    counts a pull in the hold as -100%). A smaller withdrawal or any deposit is written with zero deltas: LPs on
    these venues add and remove liquidity routinely, and the study's first-withdrawal rule would wrongly trap clean
    trades. The 50% SOL trap still applies to every hold.
  * fee_est: median of (buy price / mid before - 1 - buy size / SOL vault) over small buys on a cp pool, i.e. the
    pool's swap fee seen by a buyer. DAMM v2 pools can run high dynamic fees; the study's flat 1% round trip may be
    too low for them, so read fee_est before trusting a positive result.

Output: <outdir>/flows-<dex>-<cp|cl>.jsonl (one flows-file line per pool: pool, token_mint, create_ts, dex, kind,
quote, fee_est, windows, rec{create_ts, txs}) and <outdir>/skipped.jsonl (pools with no vault found or every window
over the page cap). Then on the Mac:
    python -m tradingbot.absmove_lead --flows flows-meteora-damm-v2-cp.jsonl ... --min-sol-res 20 \
        --dip-size-sweep --dip-holds 2-3
"""
import argparse
import hashlib
import json
import os
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

RPC = "https://mainnet.helius-rpc.com/?api-key="
SOL_MINT = "So11111111111111111111111111111111111111112"
USD_MINTS = {"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT"}
QUOTES = {SOL_MINT: "SOL", **USD_MINTS}
CREDITS_PER_CALL = 10
CL_TOL = 0.05


# --- Helius ---------------------------------------------------------------------------------------------------
class Rpc:
    def __init__(self, key, max_credits, credits=0):
        self.url, self.max_credits, self.credits, self.status_filter = RPC + key, max_credits, credits, True

    def page(self, address, gte, lt, token):
        filters = {"blockTime": {"gte": int(gte), "lt": int(lt)}}
        if self.status_filter:
            filters["status"] = "succeeded"
        opts = {"transactionDetails": "full", "sortOrder": "asc", "limit": 100, "encoding": "json",
                "maxSupportedTransactionVersion": 1, "filters": filters}
        if token:
            opts["paginationToken"] = token
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTransactionsForAddress",
                           "params": [address, opts]}).encode()
        for attempt in range(6):
            if self.credits + CREDITS_PER_CALL > self.max_credits:
                raise CreditCap()
            req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    res = json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code == 429 or e.code >= 500:
                    time.sleep(min(30, 2 ** attempt))
                    continue
                raise SystemExit(f"HTTP {e.code}: {e.read()[:300]!r}")
            except Exception as exc:  # noqa: BLE001
                print(f"  retry after {exc}", file=sys.stderr)
                time.sleep(min(30, 2 ** attempt))
                continue
            self.credits += CREDITS_PER_CALL
            if res.get("error"):
                msg = str(res["error"]).lower()
                if self.status_filter and ("status" in msg or "filter" in msg):
                    print(f"  status filter refused ({res['error']}); filtering failed txs locally", file=sys.stderr)
                    self.status_filter = False
                    return self.page(address, gte, lt, token)
                raise SystemExit(f"RPC error: {res['error']}")
            return res.get("result") or {}
        raise SystemExit("gave up after retries")


class CreditCap(Exception):
    pass


# --- tx parsing -------------------------------------------------------------------------------------------------
def keys_of(tx):
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = [k if isinstance(k, str) else k.get("pubkey") for k in msg.get("accountKeys") or []]
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    return keys + list(la.get("writable") or []) + list(la.get("readonly") or [])


def _amt(b):
    u = b.get("uiTokenAmount") or {}
    v = u.get("uiAmountString")
    return float(v if v not in (None, "") else (u.get("uiAmount") or 0))


def token_rows(tx):
    """{account: (mint, owner, pre, post)} for every token account in the tx's balance lists."""
    meta, keys = tx.get("meta") or {}, keys_of(tx)
    out = {}
    for side in ("preTokenBalances", "postTokenBalances"):
        for b in meta.get(side) or []:
            i = b.get("accountIndex")
            if i is None or i >= len(keys):
                continue
            acct = keys[i]
            mint, owner, pre, post = out.get(acct, (b.get("mint"), b.get("owner"), 0.0, 0.0))
            if side == "preTokenBalances":
                pre = _amt(b)
            else:
                post = _amt(b)
            out[acct] = (mint, owner or b.get("owner"), pre, post)
    return out


def detect_vaults(txs, mint):
    """(meme_vault, quote_vault, quote_mint) by token account: the meme-mint account changed in the most txs, and
    the quote-mint account with the same owner changed in the most txs. None if not found."""
    meme_c, quote_c, owner_of = Counter(), Counter(), {}
    for tx in txs:
        if (tx.get("meta") or {}).get("err"):
            continue
        for acct, (m, owner, pre, post) in token_rows(tx).items():
            if pre == post:
                continue
            owner_of[acct] = owner
            if m == mint:
                meme_c[acct] += 1
            elif m in QUOTES:
                quote_c[(acct, m)] += 1
    for mv, _ in meme_c.most_common(3):
        own = owner_of.get(mv)
        for (qa, qm), _ in quote_c.most_common():
            if owner_of.get(qa) == own and own:
                return mv, qa, qm
    return None


def tx_row(tx, meme_v, quote_v, create_ts, to_sol):
    """Raw (t_rel, slot, payer, dm, dq_sol, m_after, q_after_sol, m_before, q_before_sol) or None if the tx did not
    move the pool's vaults."""
    if (tx.get("meta") or {}).get("err"):
        return None
    rows = token_rows(tx)
    if meme_v not in rows or quote_v not in rows:
        return None
    _, _, m0, m1 = rows[meme_v]
    _, _, q0, q1 = rows[quote_v]
    if m0 == m1 and q0 == q1:
        return None
    keys = keys_of(tx)
    bt = tx.get("blockTime") or 0
    return (round(bt - create_ts, 3), tx.get("slot"), keys[0] if keys else None, m1 - m0, (q1 - q0) * to_sol,
            m1, q1 * to_sol, m0, q0 * to_sol)


def classify_pool(raw):
    """('cp' | 'cl', fee_est). cp when a swap's price is sqrt(mid before x mid after) to within CL_TOL (median)."""
    errs, fees = [], []
    for _, _, _, dm, dq, m1, q1, m0, q0 in raw:
        if m0 <= 0 or m1 <= 0 or q0 <= 0 or q1 <= 0 or dm == 0 or dq == 0 or (dm < 0) == (dq < 0):
            continue
        ex = abs(dq / dm)
        geo = ((q0 / m0) * (q1 / m1)) ** 0.5
        errs.append(abs(ex / geo - 1.0))
        if dq > 0 and dq / q0 < 0.01:
            fees.append(ex / (q0 / m0) - 1.0 - dq / q0)
    if not errs:
        return "cp", None
    kind = "cp" if statistics.median(errs) <= CL_TOL else "cl"
    fee = round(statistics.median(fees), 5) if (fees and kind == "cp") else None
    return kind, fee


def build_rows(raw, kind, pull_frac):
    """Flows rows [t, slot, payer, dm, dq, m_after, q_after] from raw rows (see module doc for LP and cl handling)."""
    out, last_px = [], None
    for t, slot, payer, dm, dq, m1, q1, m0, q0 in raw:
        swap = dm != 0 and dq != 0 and (dm < 0) != (dq < 0)
        if swap:
            last_px = abs(dq / dm)
        elif dm <= 0 and dq < 0:                                    # withdrawal
            if not (q0 > 0 and -dq >= pull_frac * q0):
                dm = dq = 0.0
        else:                                                       # deposit or one-sided change
            dm = dq = 0.0
        m_after = m1
        if kind == "cl":
            if not last_px:
                continue
            m_after = q1 / last_px if q1 > 0 else 0.0
        out.append([t, slot, payer or "?", round(dm, 6), round(dq, 9), round(m_after, 6), round(q1, 9)])
    return out


# --- pool selection ---------------------------------------------------------------------------------------------
def dip_windows(candles, pre_s, post_s, drop=0.2):
    wins = []
    for c in candles:
        ts, o, lo = c[0], c[1], c[3]
        if o and lo and o > 0 and 1 - lo / o >= drop:
            wins.append([ts - pre_s, ts + 300 + post_s])
    wins.sort()
    merged = []
    for w in wins:
        if merged and w[0] <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], w[1])
        else:
            merged.append(w)
    return merged


def select_pools(db, dexes, days, min_liq, pre_s, post_s):
    since = time.time() - days * 86400
    q = ",".join("?" * len(dexes))
    rows = db.execute(
        f"""SELECT p.pool, p.mint, p.dex, p.created_ts, p.ohlcv, s.data d60 FROM watch_pools p
            LEFT JOIN watch_snaps s ON s.pool=p.pool AND s.age_min=60
            WHERE p.dex IN ({q}) AND p.created_ts >= ? AND p.ohlcv IS NOT NULL AND p.ohlcv != '[]'""",
        (*dexes, since)).fetchall()
    out = []
    for pool, mint, dex, cts, ohlcv, d60 in rows:
        liq = (json.loads(d60) if d60 else {}).get("liq")
        if liq is not None and liq < min_liq:
            continue
        wins = dip_windows(json.loads(ohlcv), pre_s, post_s)
        if wins:
            out.append({"pool": pool, "mint": mint, "dex": dex, "create_ts": cts, "liq60": liq, "windows": wins})
    out.sort(key=lambda p: hashlib.sha1(p["pool"].encode()).hexdigest())
    return out


def sol_price_fn(db):
    rows = db.execute("SELECT ts, sol_usd FROM watch_market WHERE sol_usd > 0 ORDER BY ts").fetchall()

    def at(ts):
        if not rows:
            return None
        lo, hi = 0, len(rows) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if rows[mid][0] < ts:
                lo = mid + 1
            else:
                hi = mid
        return rows[lo][1]
    return at


# --- main -------------------------------------------------------------------------------------------------------
def fetch_pool(rpc, p, sol_at, max_pages, pull_frac):
    """(record dict, note) or (None, reason)."""
    raw_txs, wins_ok, capped = [], [], 0
    for gte, lt in p["windows"]:
        txs, token, pages = [], None, 0
        while True:
            res = rpc.page(p["pool"], gte, lt, token)
            pages += 1
            txs += res.get("data") or []
            token = res.get("paginationToken")
            if not token or not res.get("data"):
                break
            if pages >= max_pages:
                break
        if token and pages >= max_pages:
            capped += 1
            continue                                            # window busier than the cap: dropped whole
        raw_txs.append(txs)
        wins_ok.append([gte, lt])
    if not wins_ok:
        return None, f"every window over the page cap ({capped})"
    found = detect_vaults([t for w in raw_txs for t in w], p["mint"])
    if not found:
        return None, "no vault found"
    meme_v, quote_v, qmint = found
    raw = []
    for (gte, _), txs in zip(wins_ok, raw_txs):
        to_sol = 1.0
        if qmint in USD_MINTS:
            px = sol_at(gte)
            if not px:
                return None, "USD-quoted and no SOL price"
            to_sol = 1.0 / px
        for tx in txs:
            r = tx_row(tx, meme_v, quote_v, p["create_ts"], to_sol)
            if r:
                raw.append(r)
    raw.sort(key=lambda r: (r[1] or 0))                         # stable: keeps in-slot order
    if len(raw) < 3:
        return None, "fewer than 3 pool txs"
    kind, fee = classify_pool(raw)
    rows = build_rows(raw, kind, pull_frac)
    rec = {"pool": p["pool"], "token_mint": p["mint"], "create_ts": p["create_ts"], "dex": p["dex"], "kind": kind,
           "quote": QUOTES[qmint], "fee_est": fee, "liq60": p["liq60"], "vaults": [meme_v, quote_v],
           "windows": wins_ok, "capped_windows": capped,
           "rec": {"create_ts": p["create_ts"], "txs": rows}}
    return rec, f"{kind} {QUOTES[qmint]} {len(rows)} rows, {len(wins_ok)} windows" + \
        (f", {capped} capped" if capped else "") + (f", fee {fee*100:.2f}%" if fee is not None else "")


def done_pools(outdir):
    seen = set()
    for f in os.listdir(outdir):
        if f.endswith(".jsonl"):
            with open(os.path.join(outdir, f)) as fh:
                for line in fh:
                    try:
                        seen.add(json.loads(line)["pool"])
                    except (ValueError, KeyError):
                        pass
    return seen


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--outdir", default="/data/deepdip/flows")
    ap.add_argument("--dexes", default="meteora-damm-v2,raydium")
    ap.add_argument("--days", type=float, default=30)
    ap.add_argument("--min-liq", type=float, default=2500.0, help="USD at 60 min (20 SOL guard floor ~ $2.7k)")
    ap.add_argument("--pre-s", type=int, default=600)
    ap.add_argument("--post-s", type=int, default=600)
    ap.add_argument("--max-pools", type=int, default=250)
    ap.add_argument("--max-credits", type=int, default=50000)
    ap.add_argument("--max-pages", type=int, default=30, help="pages (100 txs) per window before it is dropped")
    ap.add_argument("--pull-frac", type=float, default=0.3)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="list the selection and exit (no Helius)")
    a = ap.parse_args(argv)
    db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=60)
    dexes = [d.strip() for d in a.dexes.split(",") if d.strip()]
    pools = select_pools(db, dexes, a.days, a.min_liq, a.pre_s, a.post_s)
    sol_at = sol_price_fn(db)
    by_dex = Counter(p["dex"] for p in pools)
    nwin = sum(len(p["windows"]) for p in pools[:a.max_pools])
    print(f"selected {len(pools)} pools with a 20%+ candle ({dict(by_dex)}); taking up to {a.max_pools} "
          f"({nwin} windows); credit cap {a.max_credits}", flush=True)
    if a.dry_run:
        for p in pools[:a.max_pools][:20]:
            print(f"  {p['dex']:16} {p['pool']} liq60 {p['liq60']} windows {len(p['windows'])}")
        return
    key = os.environ.get("HELIUS_API_KEY", "")
    if not key:
        raise SystemExit("HELIUS_API_KEY is not set (main key only)")
    os.makedirs(a.outdir, exist_ok=True)
    skip = done_pools(a.outdir) if a.resume else set()
    if not a.resume:
        for f in os.listdir(a.outdir):
            if f.endswith(".jsonl"):
                raise SystemExit(f"{a.outdir} already has {f}: pass --resume, or use a new --outdir")
    rpc = Rpc(key, a.max_credits)
    n_ok = n_skip = 0
    t0 = time.time()
    for i, p in enumerate(pools[:a.max_pools]):
        if p["pool"] in skip:
            continue
        try:
            rec, note = fetch_pool(rpc, p, sol_at, a.max_pages, a.pull_frac)
        except CreditCap:
            print(f"credit cap {a.max_credits} reached at pool {i}; rerun with --resume and a higher cap to go on")
            break
        if rec:
            path = os.path.join(a.outdir, f"flows-{p['dex']}-{rec['kind']}.jsonl")
            n_ok += 1
        else:
            path = os.path.join(a.outdir, "skipped.jsonl")
            rec = {"pool": p["pool"], "dex": p["dex"], "reason": note}
            n_skip += 1
        with open(path, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        print(f"[{i+1}/{min(len(pools), a.max_pools)}] {p['dex']} {p['pool'][:8]}: {note}  "
              f"(credits {rpc.credits}, {time.time()-t0:.0f}s)", flush=True)
    print(f"DONE: {n_ok} pools written, {n_skip} skipped, credits used {rpc.credits}", flush=True)


if __name__ == "__main__":
    main()
