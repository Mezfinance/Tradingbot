"""Slot-level flows for the pump.fun bonding-curve dip study (12-05, Jerome: test the dip rule on pump.fun curves).

Read only, stdlib only, no trading. Runs on Fly (supermeme) next to watch.db, beside a copy of
research/deepdip/fetch_flows.py (Helius pager, token-balance reader, pool selection are reused from it). Main Helius
key only, from HELIUS_API_KEY (already set on the machine).

    nohup nice -n 19 python fetch_curve.py --db /data/watch.db --outdir /data/curvedip/flows \
        --max-pools 300 --max-credits 50000 > fetch.log 2>&1 &
    (rerun with --resume after a stop or crash: finished pools are skipped)

Which pools: watch.db pools with dex 'pump-fun' created in the last --days (default 60: the watcher stored curve
candles only for curves created 10-14 .. 11-10) whose 5-min candles include a 20%+ fall from the open. Fixed hash
order, so a capped run is a fair sample. Windows: [candle open - --pre-s, close + --post-s], merged.

Curve maths (checked on the 12-05 probe: k constant to 2e-8, a sell's SOL out 1.79627 vs the curve's lamports
-1.796, buys 0.04916 vs +0.04916). The curve account's token ATA holds real_token + a fixed 206.9M reserve, so
    virtual_token = ATA + 73M          (ui units, 6 decimals; starts at 1,073M)
    virtual_SOL   = K / virtual_token   (K = 30 SOL x 1,073M, constant)
    real_SOL      = virtual_SOL - 30
The price (virtual_SOL / virtual_token) and a trade's SOL come from the ATA balance alone, so fees, rent and tips
never leak into the path. Each tx's curve lamport change is checked against that real-SOL change: a pool where more
than 20% of trades disagree by > 3% is skipped ('curve params differ'), so a curve on other constants never enters.

Two flows files from one fetch (same row shape as helius.launch_record: [t - create_ts, slot, payer, d_meme,
d_SOL, meme_after, SOL_after]); d_meme is always the ATA change (its sign tells buy from sell):
  * flows-curve-virtual.jsonl: SOL column = virtual SOL, meme column = virtual token. Price and constant-product
    impact are exact for a curve (sized rows are right). The SOL guard sees virtual SOL, so pass
    --min-sol-res 50 (= 20 real SOL), and the 50% trap is weaker than on pumpswap (virtual SOL halves only when
    real SOL falls from x to (x - 30) / 2).
  * flows-curve-real.jsonl: SOL column = real SOL, meme column = virtual_token x real / virtual SOL, so the price is
    the same and --min-sol-res 20 and the 50% trap mean what they mean on pumpswap. Sized impact is computed on
    real SOL, a smaller depth than the curve really has, so sizes read conservative.
Rows stop at the curve's completion (ATA at or under the reserve: the migration moves everything out).

Fees: pump.fun charges the trader on top of the curve. Per trade of >= 0.2 SOL, fee = payer's SOL change (less the
tx fee) against the curve's SOL change; medians per side go on each pool line (fee_buy, fee_sell) and in the final
summary. Use the round trip as --cost-pct in absmove_lead instead of the 1% default.

Then on the Mac:
    python -m tradingbot.absmove_lead --flows flows-curve-real.jsonl --min-sol-res 20 --cost-pct <fees> \
        --dip-size-sweep --dip-holds 2-3
    python -m tradingbot.absmove_lead --flows flows-curve-virtual.jsonl --min-sol-res 50 --cost-pct <fees> \
        --dip-size-sweep --dip-holds 2-3
"""
import argparse
import json
import os
import sqlite3
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(1, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deepdip"))
import fetch_flows as ff  # noqa: E402

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
V_SOL0 = 30.0                    # virtual SOL at launch
V_TOK0 = 1_073_000_000.0         # virtual tokens at launch (ui)
K = V_SOL0 * V_TOK0
OFFSET_UI = 73_000_000.0         # virtual_token - ATA balance
RESERVE_UI = 206_900_000.0       # ATA - real_token (stays for the migration)
LAM_TOL = 0.03
LAM_BAD_FRAC = 0.2
FEE_MIN_SOL = 0.2


def curve_state(ata_ui):
    """(virtual_token, virtual_SOL, real_SOL) from the curve ATA's ui balance."""
    vt = ata_ui + OFFSET_UI
    vs = K / vt
    return vt, vs, vs - V_SOL0


def tx_raw(tx, pool, mint, create_ts):
    """dict for one tx that moved the curve ATA, else None."""
    meta = tx.get("meta") or {}
    if meta.get("err"):
        return None
    ata = None
    for acct, (m, owner, pre, post) in ff.token_rows(tx).items():
        if m == mint and owner == pool:
            ata = (pre, post)
            break
    if ata is None or ata[0] == ata[1]:
        return None
    a0, a1 = ata
    keys = ff.keys_of(tx)
    lam = None
    if pool in keys:
        i = keys.index(pool)
        pb, qb = meta.get("preBalances") or [], meta.get("postBalances") or []
        if i < len(pb) and i < len(qb):
            lam = (qb[i] - pb[i]) / 1e9
    payer_d = None
    pb, qb = meta.get("preBalances") or [], meta.get("postBalances") or []
    if pb and qb:
        payer_d = (qb[0] - pb[0] + (meta.get("fee") or 0)) / 1e9
    return {"t": round((tx.get("blockTime") or 0) - create_ts, 3), "slot": tx.get("slot"),
            "payer": keys[0] if keys else "?", "a0": a0, "a1": a1, "lam": lam, "payer_d": payer_d}


def build(raws):
    """(virtual rows, real rows, stats) from tx dicts in block order. Stops at completion."""
    virt, real = [], []
    n_lam = n_bad = 0
    fee_b, fee_s = [], []
    complete = False
    for r in raws:
        if r["a1"] <= RESERVE_UI + 1e-6 or r["a0"] <= RESERVE_UI + 1e-6:
            complete = True
            break
        vt0, vs0, rs0 = curve_state(r["a0"])
        vt1, vs1, rs1 = curve_state(r["a1"])
        dq, dm = rs1 - rs0, r["a1"] - r["a0"]
        if r["lam"] is not None and abs(dq) > 1e-4:
            n_lam += 1
            if abs(r["lam"] - dq) > LAM_TOL * abs(dq):
                n_bad += 1
        if r["payer_d"] is not None and abs(dq) >= FEE_MIN_SOL:
            if dq > 0:
                f = -r["payer_d"] / dq - 1.0
                if -0.05 < f < 0.1:
                    fee_b.append(f)
            else:
                f = 1.0 - r["payer_d"] / -dq
                if -0.05 < f < 0.1:
                    fee_s.append(f)
        virt.append([r["t"], r["slot"], r["payer"], round(dm, 6), round(dq, 9), round(vt1, 6), round(vs1, 9)])
        real.append([r["t"], r["slot"], r["payer"], round(dm, 6), round(dq, 9),
                     round(vt1 * rs1 / vs1, 6) if rs1 > 0 else 0.0, round(rs1, 9)])
    stats = {"lam_checked": n_lam, "lam_bad": n_bad, "complete": complete,
             "fee_buy": round(statistics.median(fee_b), 5) if fee_b else None,
             "fee_sell": round(statistics.median(fee_s), 5) if fee_s else None,
             "n_fee_buy": len(fee_b), "n_fee_sell": len(fee_s)}
    return virt, real, stats


def fetch_pool(rpc, p, max_pages):
    """(virtual rec, real rec, note) or (None, None, reason)."""
    raws, wins_ok, capped = [], [], 0
    for gte, lt in p["windows"]:
        txs, token, pages = [], None, 0
        while True:
            res = rpc.page(p["pool"], gte, lt, token)
            pages += 1
            txs += res.get("data") or []
            token = res.get("paginationToken")
            if not token or not res.get("data") or pages >= max_pages:
                break
        if token and pages >= max_pages:
            capped += 1
            continue
        wins_ok.append([gte, lt])
        for tx in txs:
            r = tx_raw(tx, p["pool"], p["mint"], p["create_ts"])
            if r:
                raws.append(r)
    if not wins_ok:
        return None, None, f"every window over the page cap ({capped})"
    raws.sort(key=lambda r: r["slot"] or 0)                   # stable: keeps in-slot order
    if len(raws) < 3:
        return None, None, "fewer than 3 curve trades"
    virt, real, st = build(raws)
    if st["lam_checked"] >= 5 and st["lam_bad"] > LAM_BAD_FRAC * st["lam_checked"]:
        return None, None, f"curve params differ ({st['lam_bad']}/{st['lam_checked']} lamport mismatches)"
    if len(virt) < 3:
        return None, None, "fewer than 3 trades before completion"
    base = {"pool": p["pool"], "token_mint": p["mint"], "create_ts": p["create_ts"], "dex": "pump-fun",
            "windows": wins_ok, "capped_windows": capped, **st}
    rv = dict(base, basis="virtual", rec={"create_ts": p["create_ts"], "txs": virt})
    rr = dict(base, basis="real", rec={"create_ts": p["create_ts"], "txs": real})
    fb = f"{st['fee_buy']*100:.2f}%" if st["fee_buy"] is not None else "-"
    fs = f"{st['fee_sell']*100:.2f}%" if st["fee_sell"] is not None else "-"
    return rv, rr, (f"{len(virt)} rows, {len(wins_ok)} windows" + (f", {capped} capped" if capped else "") +
                    f", real SOL {real[-1][6]:.1f}, fee buy {fb} sell {fs}, lam bad {st['lam_bad']}/{st['lam_checked']}"
                    + (", completed" if st["complete"] else ""))


def summary(outdir):
    fb, fs, n = [], [], 0
    path = os.path.join(outdir, "flows-curve-real.jsonl")
    if not os.path.exists(path):
        return "no pools written"
    with open(path) as fh:
        for line in fh:
            d = json.loads(line)
            n += 1
            if d.get("fee_buy") is not None:
                fb.append(d["fee_buy"])
            if d.get("fee_sell") is not None:
                fs.append(d["fee_sell"])
    mb = statistics.median(fb) * 100 if fb else float("nan")
    ms = statistics.median(fs) * 100 if fs else float("nan")
    return (f"{n} pools; median fee buy {mb:.2f}% (n {len(fb)}), sell {ms:.2f}% (n {len(fs)}); "
            f"round trip ~{mb + ms:.2f}% before tips -> use as --cost-pct")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="/data/watch.db")
    ap.add_argument("--outdir", default="/data/curvedip/flows")
    ap.add_argument("--days", type=float, default=60)
    ap.add_argument("--min-liq", type=float, default=0.0, help="USD at 60 min (curves sit under ~$10k)")
    ap.add_argument("--pre-s", type=int, default=600)
    ap.add_argument("--post-s", type=int, default=600)
    ap.add_argument("--max-pools", type=int, default=300)
    ap.add_argument("--max-credits", type=int, default=50000)
    ap.add_argument("--max-pages", type=int, default=30, help="pages (100 txs) per window before it is dropped")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="list the selection and exit (no Helius)")
    a = ap.parse_args(argv)
    db = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True, timeout=60)
    pools = ff.select_pools(db, ["pump-fun"], a.days, a.min_liq, a.pre_s, a.post_s)
    nwin = sum(len(p["windows"]) for p in pools[:a.max_pools])
    print(f"selected {len(pools)} pump-fun curves with a 20%+ candle; taking up to {a.max_pools} ({nwin} windows); "
          f"credit cap {a.max_credits}", flush=True)
    if a.dry_run:
        for p in pools[:a.max_pools][:20]:
            print(f"  {p['pool']} created {time.strftime('%m-%d %H:%M', time.gmtime(p['create_ts']))} "
                  f"windows {len(p['windows'])}")
        return
    key = os.environ.get("HELIUS_API_KEY", "")
    if not key:
        raise SystemExit("HELIUS_API_KEY is not set (main key only)")
    os.makedirs(a.outdir, exist_ok=True)
    if a.resume:
        skip = ff.done_pools(a.outdir)
    else:
        skip = set()
        for f in os.listdir(a.outdir):
            if f.endswith(".jsonl"):
                raise SystemExit(f"{a.outdir} already has {f}: pass --resume, or use a new --outdir")
    rpc = ff.Rpc(key, a.max_credits)
    n_ok = n_skip = 0
    t0 = time.time()
    todo = pools[:a.max_pools]
    for i, p in enumerate(todo):
        if p["pool"] in skip:
            continue
        try:
            rv, rr, note = fetch_pool(rpc, p, a.max_pages)
        except ff.CreditCap:
            print(f"credit cap {a.max_credits} reached at pool {i}; rerun with --resume and a higher cap to go on")
            break
        if rv:
            for rec, name in ((rv, "flows-curve-virtual.jsonl"), (rr, "flows-curve-real.jsonl")):
                with open(os.path.join(a.outdir, name), "a") as fh:
                    fh.write(json.dumps(rec) + "\n")
            n_ok += 1
        else:
            with open(os.path.join(a.outdir, "skipped.jsonl"), "a") as fh:
                fh.write(json.dumps({"pool": p["pool"], "dex": "pump-fun", "reason": note}) + "\n")
            n_skip += 1
        print(f"[{i+1}/{len(todo)}] {p['pool'][:8]}: {note}  (credits {rpc.credits}, {time.time()-t0:.0f}s)",
              flush=True)
    print(f"DONE: {n_ok} pools written, {n_skip} skipped, credits used {rpc.credits}", flush=True)
    print("FEES: " + summary(a.outdir), flush=True)


if __name__ == "__main__":
    main()
