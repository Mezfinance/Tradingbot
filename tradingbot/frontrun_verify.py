"""Verify the live front-run box is reading signals correctly.

The gate scoring (precursor_gate) and the online SlotBank (frontrun_live) are already pinned to the study
field-for-field by tests/test_frontrun_live.py and tests/test_precursor_gate.py. So given a CORRECT per-slot
series the box fires exactly where the backtest did -- the one thing those tests can't cover is whether the box's
live ShredStream aggregation reproduces the chain's slots. This module closes that seam: it replays each pool the
box fired on through the study's OWN ground-truth path (Helius history_from_start -> launch_record -> slot_flow ->
frontrun_live.SlotBank + precursor_gate) and checks the gate fires on the box's fire slot, with the same
sym / m2 / eta the box logged.

The replay uses the VISIBILITY the gate was fit on (`gate["vis"]`, default 'full'): a 'direct' gate is replayed
through slot_flow(vis='direct') on vis-tagged recs, so the verifier reads the box's OWN view (top-level pumpswap
only). A gate fit on 'full' but scored against the box's direct view fires on the wrong slots -- fit and verify
on the same view (flurry-study --frontrun --gate-vis direct).

Why this isolates the feed, not the brain: the precursor gate is price- and magnitude-free (every predictor is a
symbol / motif / wallet-rank / sell-count), so a reserve-basis or vq mismatch CANNOT change which slots fire. Only
the per-slot wallet set (fee payer), the buy/sell classification, and emitting a record for every slot (dead slots
included, for the motifs / age) can -- and those are exactly what a mismatch here points at.

Run on Fly or the box with the RESEARCH Helius key (never the live key):
    python -m tradingbot frontrun-verify --fires ~/front-fires.jsonl --gate gate.json --tier 1 --fetch
    python -m tradingbot frontrun-verify --pairs "FULLPOOL:SLOT,FULLPOOL2:SLOT2" --gate gate.json --tier 1 --fetch

The box must log the FULL pool address (and ideally token_mint) on each fire; a truncated pool cannot be fetched.
"""
import json
import re

from . import flurry_study as fl
from . import frontrun_live as live
from . import precursor_gate as pg
from .data import helius as he
from .data import pumpswap

_FIRE_RE = re.compile(r"GATE FIRE\s+(\S+)\s+slot\s+(\d+)")


STAKE_USD = 50.0    # $/trade for the mid-to-mid $ estimate (matches the study's $/fire)
COST_PCT = 0.01     # round-trip cost charged to the scalp
RET_CAP = 3.0       # +300% cap (codebase standard; -100% floor)


def parse_fires(text: str) -> list[dict]:
    """Accept a JSON list / JSONL of {pool, slot, token_mint?, sym?, m2?, eta?} OR a raw box log (grep the
    'GATE FIRE <pool> slot <N>' lines). Returns [{pool, slot, box}] where box holds whatever the box recorded."""
    text = text.strip()
    out: list[dict] = []
    if text.startswith("[") or text.lstrip().startswith("{"):
        rows = json.loads(text) if text.startswith("[") else [json.loads(x) for x in text.splitlines() if x.strip()]
        for r in rows:
            sl = r.get("slot", r.get("signal_slot"))     # the live box writes 'signal_slot'; verify uses 'slot'
            if r.get("pool") and sl is not None:
                box = {k: r[k] for k in ("sym", "m2", "m3", "eta") if k in r}
                out.append({"pool": r["pool"], "slot": int(sl), "mint": r.get("token_mint"), "box": box})
        return out
    for m in _FIRE_RE.finditer(text):               # fall back to parsing a plain log blob
        out.append({"pool": m.group(1), "slot": int(m.group(2)), "mint": None, "box": {}})
    return out


def parse_pairs(spec: str) -> list[dict]:
    """"pool:slot[:mint],pool:slot" -> [{pool, slot, mint, box:{}}]. For feeding box-logged fires by hand."""
    out = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        bits = part.split(":")
        out.append({"pool": bits[0], "slot": int(bits[1]), "mint": (bits[2] if len(bits) > 2 else None), "box": {}})
    return out


def _resolve_mint(helius, pool: str) -> str | None:
    """The pool's token mint from its on-chain account (pumpswap layout). launch_record needs it to read vaults."""
    acc = helius.accounts([pool])
    if not acc or not acc.get(pool):
        return None
    parsed = pumpswap.parse_pool(acc[pool][1])
    return parsed.get("token_mint") if parsed else None


def _is_truncated(fired_slot: int, flow: dict, reached: bool) -> bool:
    """True when the fetch was page-capped (reached=False) BEFORE the fired slot, so the fired slot is missing
    from the offline flow for a fetch reason, not a feed/box bug -- raise --pages to include it. A fired slot
    at or below the last fetched slot but still not an active slot IS a real divergence (box fired on a dead
    slot). An injected rec (tests / a box-dumped series) is complete, so reached is True and this is never hit."""
    if reached:
        return False
    slots = flow.get("slots") or []
    last = slots[-1]["slot"] if slots else -1
    return fired_slot > last


def verify_one(fire: dict, gate: dict, tier: str = "1", flurry_min: int = 3, helius=None,
               rec: dict | None = None, span_s: float = 180.0, max_pages: int | None = None,
               box_exact: bool = False, hybrid: bool = False, ws_only: bool = False,
               start_ts: float | None = None) -> dict:
    """Replay one fired pool through the study's ground-truth path and score the box's gate on every slot.
    `rec` (a launch_record dict) short-circuits the fetch -- used by tests and when the box dumped its own series.
    `box_exact` builds the ground truth with the box's LUT drop replicated (launch_record vis_box_exact), so a
    `direct` gate is verified against EXACTLY what the box can see -- a MISMATCH that survives box_exact is a
    deeper gap than LUT (shred loss); one that vanishes is the drop_lut completeness gap.
    `hybrid` builds the ground truth as flurry_study._hybrid_bank (the box's live architecture: the CURRENT slot
    scored from the DIRECT shred view, the prior slots rebased to the FULL Helius view) instead of a single-vis
    SlotBank -- so a hybrid-gate box fire is verified against the exact offline hybrid the gate was fit on.
    `start_ts` (the pool's first-seen time from the box --capture, or (first_seen, fired_slot_sec) from
    capture_align) aligns the fetch to the captured TRADING window as localshred-merge does (history_window from
    start-30 for max(span_s, fired_sec+30)+60 s, so a late fire is still inside the window) instead of the pool's
    creation tx. A hand-made pool's trading can start minutes after creation, so a creation-anchored fetch can
    hold < 3 priced slots ("no flow") or run out of pages before the fire ("truncated")."""
    pool, slot, box = fire["pool"], int(fire["slot"]), fire.get("box") or {}
    is_cap = isinstance(rec, dict) and ("confirmed" in rec or "shred" in rec)   # a box capture, not a launch_record
    ws = ws_only or is_cap                          # single complete feed, no rebase (the box's + study's own path)
    hybrid = hybrid and not ws                      # ws-only never rebases, whatever the gate stamped
    gate_vis = "ws-only" if ws else gate.get("vis", "full")   # replay through the view the gate was fit on
    res = {"pool": pool, "slot": slot, "box": box, "vis": gate_vis}
    reached = True                                  # an injected rec/capture is complete; only a real fetch truncates
    if rec is None:
        if helius is None:
            res["status"] = "no helius"
            return res
        mint = fire.get("mint") or _resolve_mint(helius, pool)
        if not mint:
            res["status"] = "mint unresolved"
            return res
        pages = max_pages or fl.MAX_PAGES
        if start_ts:                                # capture-aligned (the merge's window), not creation-anchored
            t0, fire_sec = (start_ts if isinstance(start_ts, (tuple, list)) else (start_ts, None))
            span = max(span_s, float(fire_sec) + 30) if fire_sec is not None else span_s   # reach the fired slot
            res["window"] = [round(float(t0) - 30, 1), round(span + 60, 1)]
            txs, ok = helius.history_window(pool, float(t0) - 30, span + 60, pages)
            reached = ok and len(txs) < 100 * pages   # a full last page = page-capped (may stop short of the fire)
            win = span + 90
        else:
            txs, reached, _err = helius.history_from_start(pool, span_s, pages)
            win = span_s
        res["aligned"] = bool(start_ts)
        rec = he.launch_record(txs, pool, mint, window_s=win, with_vis=(hybrid or (not ws and gate_vis != "full")),
                               vis_box_exact=box_exact)
    saved_vq, saved_c, saved_da = fl.USE_VQ, fl.CAUSAL_WALLET, fl.DROP_ARTIFACTS
    try:
        fl.USE_VQ = False                           # the gate is price-free, so the basis cannot change a fire
        if ws:
            fl.CAUSAL_WALLET = True                 # causal (online) wallet ranks, as the gate was fit
            fl.DROP_ARTIFACTS = True                # score the capture EXACTLY as --frontrun fit it (reserve-collapse drop)
            flow = (fl._flow_from_series(rec.get("confirmed") or [], priced=True) if is_cap
                    else fl.slot_flow(rec, "full"))  # the single complete+priced feed the box serves -- no rebase
            recs = None
        elif hybrid:
            fl.CAUSAL_WALLET = True                 # the frontrun gate is fit on causal (online) wallet ranks
            flow = fl.slot_flow(rec, "direct")      # fires land on direct (shred) slots; prices feed the fwd move
            recs = fl._hybrid_bank(rec, 0.0, fl._tgt(flurry_min=flurry_min))  # direct current + full rebased prior
        else:
            flow = fl.slot_flow(rec, gate_vis)      # direct = only top-level pumpswap (what the box decodes)
            recs = None
    finally:
        fl.USE_VQ, fl.CAUSAL_WALLET, fl.DROP_ARTIFACTS = saved_vq, saved_c, saved_da
    if not flow or (hybrid and not recs):
        res["status"] = "no flow (pool had < 3 priced slots in history)"
        return res
    slots = flow["slots"]
    bank = None if hybrid else live.SlotBank(flurry_min)
    thr = (gate.get("threshold") or {}).get(str(tier))
    hold = int(gate.get("hold", 2))
    fired, at = [], None
    for i, s in enumerate(slots):
        r = recs[i] if hybrid else bank.push(s)     # hybrid recs align to the direct-flow slots (same slot_flow)
        e = pg.eta(r, gate)
        hit = thr is not None and e >= float(thr)
        if hit:
            fired.append(s["slot"])
        if s["slot"] == slot:
            # abs_move AT the signal slot = the backrun discriminator: ~0 => a genuine precursor fire (the move
            # is ahead, in N+1..N+hold); large => the fire overlaps a move already landed (backrun contamination).
            # In hybrid the current-slot abs_move is zeroed (shreds carry no price), so it is always ~0 by design.
            entry = s.get("price") or fl._price_at(slots, slot)
            price_np1 = fl._price_at(slots, slot + 1)           # price at the ENTRY slot N+1
            exitp = fl._price_at(slots, slot + hold)
            fwd = (exitp / entry - 1.0) if (entry and exitp) else None
            m_np1 = (abs(price_np1 / entry - 1.0) if (entry and price_np1) else None)  # the move IN the entry slot N+1
            ret = (max(-1.0, min(RET_CAP, fwd - COST_PCT)) if fwd is not None else None)  # mid-to-mid scalp net of cost
            pull_slot = flow.get("pull_slot")
            guard = fl.pull_guard(slots, slot, slot + hold)   # SOL-reserve guard (fl.PULL_GUARD, CLI default on)
            if pull_slot is not None and slot < pull_slot <= slot + hold:
                guard = "pull"                                 # an LP withdrawal inside the hold window
            if guard in ("pull", "trap"):
                ret = -1.0                                     # trapped: a pull/collapse is a loss, never a big move
            elif guard == "skip":
                ret = None                                     # near-empty pool: no tradeable price
            at = {"sym": r["sym"], "m2": r["m2"], "m3": r["m3"], "eta": round(e, 4), "fires": hit,
                  "abs_move": round(float(r["f"].get("abs_move", 0.0)), 4),
                  "abs_move_np1": (round(m_np1, 4) if m_np1 is not None else None),
                  "fwd_move": (round(fwd, 4) if fwd is not None else None),
                  "ret": (round(ret, 4) if ret is not None else None),
                  "guard": guard, "sol_n": fl._sol_at(slots, slot),
                  "usd": (round(STAKE_USD * ret, 2) if ret is not None else None)}
    if at is None and _is_truncated(slot, flow, reached):
        res["status"] = "truncated"
        res["note"] = "fetch capped at %d pages before the fired slot (raise --pages; not a box error)" % (max_pages or fl.MAX_PAGES)
        return res
    res["status"] = "ok"
    res["n_slots"] = len(flow["slots"])
    res["in_flow"] = at is not None
    res["offline"] = at
    res["fired_slots"] = fired
    res["reproduced"] = bool(at and at["fires"])    # the box fire reproduces on chain ground truth
    if at and box:                                  # field-by-field agreement where the box recorded its record
        res["match"] = {k: (box.get(k) == at.get(k)) for k in ("sym", "m2", "m3") if k in box}
        if "eta" in box:
            res["match"]["eta"] = abs(float(box["eta"]) - at["eta"]) < 0.02
    return res


def verify(fires: list[dict], gate: dict, helius=None, have: dict | None = None,
           tier: str = "1", flurry_min: int = 3, span_s: float = 180.0, max_pages: int | None = None,
           box_exact: bool = False, hybrid: bool = False, ws_only: bool = False,
           start_ts: dict | None = None) -> dict:
    """Verify every fire. `start_ts` (pool -> first-seen ts, from capture_start_ts) aligns each fetch to the
    captured trading window (see verify_one). `have` (pool -> launch_record OR box-capture dict) injects ground truth without Helius.
    ws_only: score the capture's single complete+priced feed (confirmed series) through SlotBank with NO rebase --
    the box's and study's own path, so a train=serve gate reproduces by construction (frontrun-verify is then an
    integration check: did the live fires come from the captured feed, not a hybrid reconstruction)."""
    hybrid = (hybrid or bool(gate.get("hybrid"))) and not ws_only   # ws-only never rebases, whatever the gate stamped
    if "_terms" not in gate:
        pg.compile_gate(gate)
    rows = [verify_one(f, gate, tier, flurry_min, helius=helius,
                       rec=(have or {}).get(f["pool"]), span_s=span_s, max_pages=max_pages,
                       box_exact=box_exact, hybrid=hybrid, ws_only=ws_only,
                       start_ts=_align_for(start_ts, f)) for f in fires]
    ok = [r for r in rows if r.get("status") == "ok"]
    repro = sum(1 for r in ok if r["reproduced"])
    trunc = sum(1 for r in rows if r.get("status") == "truncated")
    usd = [r["offline"]["usd"] for r in ok if (r.get("offline") or {}).get("usd") is not None]
    return {"tier": tier, "vis": gate.get("vis", "full"), "box_exact": box_exact, "hybrid": hybrid,
            "n_fires": len(fires), "n_checked": len(ok), "n_reproduced": repro, "n_diverged": len(ok) - repro,
            "n_truncated": trunc, "dist": _distance(ok), "rows": rows,
            "usd_total": round(sum(usd), 2), "usd_n": len(usd), "usd_stake": STAKE_USD}


def capture_start_ts(path: str) -> dict:
    """pool -> [(create_ts, {slot: sec}), ...] from a box --capture JSONL: every captured window of the pool (a
    pool can be closed and re-opened, giving several rows), with each captured slot's offset from first-seen.
    _align_for picks the window holding the fired slot, so verify fetches the window the fire came from."""
    out: dict = {}
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            p = r.get("pool")
            if not p or not r.get("create_ts"):
                continue
            secs = {int(x[1]): float(x[0]) for x in (r.get("slots") or []) if len(x) > 1}
            out.setdefault(p, []).append((float(r["create_ts"]), secs))
    return out


def _align_for(windows: dict | None, fire: dict):
    """The (first_seen, fired_slot_sec) fetch anchor for one fire: the capture window that holds the fired slot;
    else the latest window that opened before it (fire_sec estimated at 0.4 s/slot); else the richest window.
    None when the pool is not in the capture (falls back to the creation-anchored fetch)."""
    wins = (windows or {}).get(fire["pool"])
    if not wins:
        return None
    slot = int(fire["slot"])
    for t0, secs in wins:
        if slot in secs:
            return (t0, secs[slot])
    before = [(min(secs), t0, secs) for t0, secs in wins if secs and min(secs) <= slot]
    if before:
        s0, t0, secs = max(before)
        return (t0, secs[s0] + 0.4 * (slot - s0))
    t0, secs = max(wins, key=lambda w: len(w[1]))
    return (t0, None)


def _distance(ok: list[dict]) -> dict:
    """How far off the live box is from the offline ground truth, quantified. repro_rate is the headline: the
    share of box fires the offline hybrid also fires on. The misses split by CAUSE: a box fire on a slot the
    offline gate would NOT fire (present_nofire -> the features crossed threshold live but not offline: usually a
    rebased prior symbol differing, i.e. timing/decode) vs a box fire on a slot the offline flow does not even
    hold (absent -> the live aggregated a slot chain history does not show). Symbol-agreement rates and the mean
    |eta gap| say how close the scoring is even when it does fire."""
    n = len(ok)
    repro = sum(1 for r in ok if r["reproduced"])
    present_nofire = sum(1 for r in ok if r["in_flow"] and not r["reproduced"])
    absent = sum(1 for r in ok if not r["in_flow"])
    sym_ck = sym_ok = m2_ck = m2_ok = 0
    deta: list[float] = []
    for r in ok:
        mm = r.get("match") or {}
        if "sym" in mm:
            sym_ck += 1; sym_ok += bool(mm["sym"])
        if "m2" in mm:
            m2_ck += 1; m2_ok += bool(mm["m2"])
        o, b = r.get("offline") or {}, r.get("box") or {}
        if o.get("eta") is not None and "eta" in b:
            deta.append(abs(float(b["eta"]) - float(o["eta"])))
    return {"checked": n, "reproduced": repro, "repro_rate": (repro / n if n else None),
            "present_but_offline_nofire": present_nofire, "slot_absent_offline": absent,
            "sym_checked": sym_ck, "sym_match": sym_ok, "sym_rate": (sym_ok / sym_ck if sym_ck else None),
            "m2_checked": m2_ck, "m2_match": m2_ok, "m2_rate": (m2_ok / m2_ck if m2_ck else None),
            "mean_abs_eta_gap": (sum(deta) / len(deta) if deta else None)}


def render(out: dict) -> str:
    _mode = ("HYBRID: direct current slot + Helius-rebased prior" if out.get("hybrid")
             else "gate vis '%s'%s" % (out.get("vis", "full"), " = the box view" if out.get("vis") == "direct" else ""))
    L = [f"FRONT-RUN FEED VERIFY  (tier {out['tier']}: top {out['tier']}%,  {_mode}"
         f"{',  BOX-EXACT: ground truth drops LUT swaps too' if out.get('box_exact') else ''})",
         f"  fires {out['n_fires']}  checked {out['n_checked']}  "
         f"reproduced {out['n_reproduced']}  DIVERGED {out['n_diverged']}"
         + (f"  truncated {out['n_truncated']}" if out.get('n_truncated') else ""), ""]
    d = out.get("dist") or {}
    if d.get("checked"):
        pct = lambda x: "n/a" if x is None else f"{x * 100:.0f}%"
        L += [f"  HOW FAR OFF  (checked {d['checked']})",
              f"    reproduced          {d['reproduced']}/{d['checked']}  ({pct(d.get('repro_rate'))})"
              "   <- share of box fires the offline hybrid also fires on",
              f"    of the misses:      {d['present_but_offline_nofire']} fired where offline would NOT "
              "(features/timing: prior symbol differs)",
              f"                        {d['slot_absent_offline']} fired on a slot absent from offline "
              "(shred decode / feed)",
              f"    current sym agree   {d['sym_match']}/{d['sym_checked']}  ({pct(d.get('sym_rate'))})"
              "   <- shred decode fidelity",
              f"    prior sym (m2) agree {d['m2_match']}/{d['m2_checked']}  ({pct(d.get('m2_rate'))})"
              "  <- Helius rebase fidelity",
              f"    mean |eta gap|      {'n/a' if d.get('mean_abs_eta_gap') is None else format(d['mean_abs_eta_gap'], '.3f')}"
              "   <- scoring closeness when it does fire", ""]
    L.append(f"  {'pool':<20}{'slot':>12}{'in?':>5}{'fires?':>7}{'sym':>5}{'m2':>5}{'eta':>8}"
             f"{'absmv@N+1':>10}{'fwd':>8}{'$':>8}  kind  match")
    for r in out["rows"]:
        if r.get("status") != "ok":
            L.append(f"  {r['pool'][:20]:<20}{r['slot']:>12}  -- {r.get('status')}")
            continue
        o = r["offline"] or {}
        mm = r.get("match")
        ms = "" if mm is None else ("ok" if all(mm.values()) else "MISMATCH " + ",".join(k for k, v in mm.items() if not v))
        flag = "  <-- box fired but ground truth does NOT" if not r["reproduced"] else ""
        am = o.get("abs_move")             # @N: the backrun discriminator (kept for `kind`)
        amp = o.get("abs_move_np1")        # @N+1: the move IN the entry slot (displayed)
        fw = o.get("fwd_move")
        usd = o.get("usd")
        # abs_move at N near 0 = clean precursor (front-run); large = overlaps a landed move (backrun territory)
        kind = "?" if am is None else ("precursor" if am < 0.01 else "backrun?")
        L.append(f"  {r['pool'][:20]:<20}{r['slot']:>12}{('y' if r['in_flow'] else 'n'):>5}"
                 f"{('y' if o.get('fires') else 'n'):>7}{str(o.get('sym','')):>5}{str(o.get('m2','')):>5}"
                 f"{(o.get('eta') if o.get('eta') is not None else 0):>8.3f}"
                 f"{(amp if amp is not None else 0):>10.4f}{(fw if fw is not None else 0):>+8.3f}"
                 f"{(usd if usd is not None else 0):>+8.2f}  {kind:<10}{ms}{flag}")
    if out.get("usd_n"):
        L += ["", f"  $ RESULT  {out['usd_total']:+.2f} over {out['usd_n']} priced fires "
                  f"(mid-to-mid, ${out.get('usd_stake', STAKE_USD):.0f}/trade, {COST_PCT * 100:.0f}% cost, "
                  f"+{RET_CAP * 100:.0f}% cap)",
              "    OPTIMISTIC: mid-to-mid overstates the up-side (fills buy the spike, sell the reversion); "
              "the live NET fire run is the real number."]
    if out.get("n_truncated"):
        L += ["", f"  {out['n_truncated']} fires were FETCH-TRUNCATED (busy pool, history capped before the slot) --",
              "  not divergences; raise --pages to fetch them. They are excluded from reproduced/DIVERGED."]
    if out["n_diverged"]:
        if out.get("hybrid"):
            L += ["", "  DIVERGED under HYBRID = the box's live hybrid (shred current slot + Helius-rebased prior)",
                  "  did not reproduce the offline _hybrid_bank on the same pool history. A MISMATCH on the PRIOR",
                  "  symbol (m2/m3) points at the rebase landing late (the full slot arrived after the direct fire",
                  "  -> prev '.'; raise --shred-delay-s or buffer); a MISMATCH on the current sym points at the shred",
                  "  decode (per-slot buyer keys[0] / buy-sell classification). box fired but ground truth does NOT",
                  "  = the live rebase surfaced a precursor the offline hybrid did not."]
        elif out.get("box_exact"):
            L += ["", "  DIVERGED under BOX-EXACT = the gap SURVIVES replicating the box's LUT drop, so it is NOT",
                  "  drop_lut completeness -- it is deeper (shreds lost upstream, invisible to drop_parse). No",
                  "  LUT resolver on the current feed fixes this; the complete-tx decode (LocalShred) is the answer."]
        else:
            L += ["", "  DIVERGED fires = the box's live slot aggregation did not reproduce on chain ground truth.",
                  "  Re-run with --box-exact: if the mismatches VANISH, the cause is the box's drop_lut (LUT-pooled",
                  "  direct swaps it can't resolve) and a LUT resolver / LocalShred fixes it; if they SURVIVE, the",
                  "  gap is deeper than LUT. Otherwise check the per-slot buyer (keys[0]) and buy/sell classification."]
    elif out["n_checked"]:
        tail = " under BOX-EXACT -> the ONLY gap was the box's LUT drop (drop_lut); resolve LUTs and the box is correct." \
            if out.get("box_exact") else " -> the live feed reads slots correctly."
        L += ["", "  Every checked box fire reproduces on Helius ground truth" + tail]
    return "\n".join(L)


# --- gate replay over a merged capture (11-29) --------------------------------------------------------------------
REPLAY_HOLDS = (1, 2, 3, 5)


def _open_sol(slots: list[dict]) -> float | None:
    """The pool's opening SOL reserve: the first known end-of-slot SOL reserve in the flow."""
    for s in slots:
        if s.get("sol") is not None:
            return float(s["sol"])
    return None


def _open_trap(slots: list[dict], s0: int, end: int, open_sol: float | None, frac: float) -> bool:
    """True when the SOL reserve is at or below frac x the pool's OPENING SOL anywhere in (s0, end] (Jerome's
    post-hoc rug rule: SOL falls to 10% of the open)."""
    if not open_sol or frac <= 0:
        return False
    floor = frac * open_sol
    return any(s0 < s["slot"] <= end and s.get("sol") is not None and s["sol"] <= floor for s in slots)


def _sized(ret: float | None, sol_n: float | None, size_frac: float, fixed_sol: float) -> float | None:
    """A mid-to-mid scalp return re-priced at a trade of size_frac x the pool's SOL at N: minus the round-trip
    constant-product impact (~2 x size_frac) and the fixed per-trade SOL cost over the notional. -100% stays -100%."""
    if ret is None:
        return None
    if ret <= -0.999 or size_frac <= 0:
        return ret
    notional = size_frac * (sol_n or 0.0)
    if notional <= 0:
        return None
    return max(-1.0, ret - 2.0 * size_frac - fixed_sol / notional)


def replay_gate(have: dict, gate: dict, tier: str = "1", flurry_min: int = 3, holds=REPLAY_HOLDS,
                cost: float = COST_PCT, stake: float = STAKE_USD, vis: str | None = None,
                open_drop: float = 0.0, size_frac: float = 0.0, fixed_sol: float = 0.0,
                create_ts: dict | None = None) -> dict:
    """Score a FIXED exported gate on every slot of an already-merged capture (localshred-merge output: our shred
    counts + the Helius end-of-slot reserves per slot), with no Helius fetch. A slot fires where precursor_gate.eta
    clears the tier threshold, exactly as the live box decides (SlotBank over the gate's vis); each fire is scalped
    front of N+1 -> N+1+hold on the real reserves via flurry_study._scalp, so the pull guard (fl.PULL_GUARD) and the
    -100% pull trap apply. Every hold in `holds` is scored both with the guard as set and with it OFF, so the table
    shows how much of the result was pulls / reserve collapses."""
    thr = (gate.get("threshold") or {}).get(str(tier))
    if thr is None:
        raise ValueError("gate has no tier %r (has %s)" % (tier, sorted((gate.get("threshold") or {}))))
    view = vis or gate.get("vis") or "full"          # as verify (merged rows are all tagged visible)
    if view not in ("full", "direct", "buyer_plus"):
        view = "full"                                  # e.g. a ws-only fit: one complete feed
    fires, n_pools, n_slots = [], 0, 0
    saved = fl.USE_VQ, fl.CAUSAL_WALLET, fl.DROP_ARTIFACTS, fl.PULL_GUARD
    guard_on = fl.PULL_GUARD
    try:
        fl.USE_VQ, fl.CAUSAL_WALLET, fl.DROP_ARTIFACTS = False, True, True
        for pool, rec in have.items():
            if not isinstance(rec, dict) or "txs" not in rec:
                continue                                       # only merged launch_record recs carry reserves
            flow = fl.slot_flow(rec, view)
            if not flow:
                continue
            n_pools += 1
            slots = flow["slots"]
            n_slots += len(slots)
            osol = _open_sol(slots)
            bank = live.SlotBank(flurry_min)
            for i, s in enumerate(slots):
                r = bank.push(s)
                if pg.eta(r, gate) < float(thr):
                    continue
                f = {"pool": pool, "slot": s["slot"], "sol_n": fl._sol_at(slots, s["slot"]),
                     "ts": (create_ts or {}).get(pool) or (rec.get("create_ts") or 0)}
                for h in holds:
                    fl.PULL_GUARD = guard_on
                    g = fl._scalp(slots, flow["pull_slot"], i, h, cost)
                    if g is not None and open_drop > 0 and _open_trap(slots, s["slot"], s["slot"] + h, osol,
                                                                      1.0 - open_drop):
                        g = -1.0                               # SOL fell to (1-open_drop) of the open: rug
                    f["g%d" % h] = g
                    f["s%d" % h] = _sized(g, f["sol_n"], size_frac, fixed_sol) if size_frac > 0 else None
                    f["guard%d" % h] = fl.pull_guard(slots, s["slot"], s["slot"] + h) if guard_on else None
                    fl.PULL_GUARD = False
                    f["raw%d" % h] = fl._scalp(slots, flow["pull_slot"], i, h, cost)
                fires.append(f)
    finally:
        fl.USE_VQ, fl.CAUSAL_WALLET, fl.DROP_ARTIFACTS, fl.PULL_GUARD = saved

    def agg(key):
        v = sorted(f[key] for f in fires if f.get(key) is not None)
        if not v:
            return {"n": 0}
        return {"n": len(v), "mean": sum(v) / len(v), "median": v[len(v) // 2],
                "win": sum(1 for x in v if x > 0) / len(v), "rugged": sum(1 for x in v if x <= -0.999) / len(v),
                "usd": stake * sum(v)}
    ts_sorted = sorted(f["ts"] for f in fires if f.get("ts"))
    cut = ts_sorted[len(ts_sorted) // 2] if ts_sorted else None

    def agg_half(key, first):
        if cut is None:
            return {"n": 0}
        v = sorted(f[key] for f in fires if f.get(key) is not None and f.get("ts")
                   and ((f["ts"] < cut) if first else (f["ts"] >= cut)))
        if not v:
            return {"n": 0}
        return {"n": len(v), "mean": sum(v) / len(v), "median": v[len(v) // 2],
                "win": sum(1 for x in v if x > 0) / len(v), "rugged": sum(1 for x in v if x <= -0.999) / len(v)}
    halves = {h: {"g1": agg_half("g%d" % h, True), "g2": agg_half("g%d" % h, False),
                  "s": agg("s%d" % h), "s1": agg_half("s%d" % h, True), "s2": agg_half("s%d" % h, False)}
              for h in holds}
    table = {h: {"guard": agg("g%d" % h), "noguard": agg("raw%d" % h),
                 "trap": sum(1 for f in fires if f.get("guard%d" % h) == "trap"),
                 "skip": sum(1 for f in fires if f.get("guard%d" % h) == "skip")} for h in holds}
    return {"tier": str(tier), "vis": view, "threshold": float(thr), "pools": n_pools, "slots": n_slots,
            "fires": len(fires), "fire_pools": len({f["pool"] for f in fires}), "guard_on": guard_on,
            "cost": cost, "stake": stake, "table": table, "rows": fires, "halves": halves,
            "open_drop": open_drop, "size_frac": size_frac, "fixed_sol": fixed_sol}


def render_replay(out: dict, top: int = 10) -> str:
    L = ["GATE REPLAY on merged capture  (tier %s = threshold %.4f, vis %s, cost %.1f%%, $%.0f/fire, pull guard %s)"
         % (out["tier"], out["threshold"], out["vis"], 100 * out["cost"], out["stake"], "ON" if out["guard_on"] else "OFF"),
         "  pools %d  slots %d  fires %d on %d pools (%.3f%% of slots)"
         % (out["pools"], out["slots"], out["fires"], out["fire_pools"], 100.0 * out["fires"] / max(out["slots"], 1)), "",
         "  hold  | WITH GUARD: n   mean   median  win   rugged   $total | NO GUARD: n   mean   median   $total | trap skip"]
    for h, t in out["table"].items():
        g, r = t["guard"], t["noguard"]
        def c(a):
            return ("%4d %+7.1f%% %+6.1f%% %4.0f%% %5.0f%% %+9.2f" % (a["n"], 100 * a["mean"], 100 * a["median"],
                    100 * a["win"], 100 * a["rugged"], a["usd"])) if a["n"] else "   0      -       -     -      -          -"
        def c2(a):
            return ("%4d %+7.1f%% %+6.1f%% %+9.2f" % (a["n"], 100 * a["mean"], 100 * a["median"], a["usd"])) if a["n"] \
                else "   0      -       -          -"
        L.append("  N+%-3d | %s | %s | %4d %4d" % (h, c(g), c2(r), t["trap"], t["skip"]))
    hv = out.get("halves") or {}
    if hv:
        def c3(a):
            return ("%4d %+7.1f%% %+6.1f%% %4.0f%% %4.0f%%" % (a["n"], 100 * a["mean"], 100 * a["median"],
                    100 * a["win"], 100 * a["rugged"])) if a.get("n") else "   0      -       -     -     -"
        L += ["", "  TIME HALVES (pools split at the median create_ts; rug = pull / guard trap%s)"
              % ("; or SOL <= %.0f%% of the open" % (100 * (1 - out["open_drop"])) if out.get("open_drop") else ""),
              "  hold  | 1st half: n   mean  median  win  rug | 2nd half: n   mean  median  win  rug"]
        for h, t in hv.items():
            L.append("  N+%-3d | %s | %s" % (h, c3(t["g1"]), c3(t["g2"])))
        if out.get("size_frac"):
            L += ["", "  SIZED: %.2f%% of pool SOL at N, impact ~2x size, fixed %.4f SOL/trade"
                  % (100 * out["size_frac"], out["fixed_sol"]),
                  "  hold  |  all: n   mean  median  win  rug | 1st half                          | 2nd half"]
            for h, t in hv.items():
                L.append("  N+%-3d | %s | %s | %s" % (h, c3(t["s"]), c3(t["s1"]), c3(t["s2"])))
    h2 = 2 if 2 in out["table"] else list(out["table"])[0]
    best = sorted((f for f in out["rows"] if f.get("g%d" % h2) is not None), key=lambda f: -f["g%d" % h2])[:top]
    if best:
        L += ["", "  top %d fires at hold %d (with guard): pool slot sol_at_N ret" % (len(best), h2)]
        L += ["    %s %d %7.2f %+7.1f%%" % (f["pool"][:8], f["slot"], f["sol_n"] or 0.0, 100 * f["g%d" % h2]) for f in best]
    return "\n".join(L)
