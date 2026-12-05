"""Live dip-buy trigger (12-03, Jerome): buy right after a 20-30% single-slot DOWN move, land N+1, sell N+1+hold.

Study basis (`absmove_lead`, 5,584 pools, guard on): a 20-30% down move in slot N, bought at the front of N+1 and
sold 3 slots later, made +1.7% mean / +0.8% median mid-to-mid after a 1% round trip. Up moves lose. Mid-to-mid on
untouched pools, so this live run is the test.

Pure logic, flat-importable on the box (no I/O). It is fed by the WS reserve view (reserve_tracker / reserve_ws:
`accountSubscribe` on each pool's two vaults at `processed`), one call per vault push:

    trig.on_reserve(pool, sol_lamports, token_units, slot)

and keeps, per pool, the end-of-slot price of the last active slot before the current one (the study's `move` is
slot-end to slot-end between active slots, price = sol/tok raw). It fires EARLY: on the first push inside slot N
whose price is between `lo` and `hi` below the previous slot's end price, because waiting for N to close (the next
push from a later slot) would miss N+1. The close-of-N move is logged later so a fire the study would not have
counted (the slot kept falling past `hi` or bounced back under `lo`) shows up.

Checks before a fire (the live form of the study's guard):
  * min SOL     sol at the fire >= `min_sol` lamports (study: --min-sol-res 20).
  * pull        sol at the fire <= `pull_frac` x sol at the end of the previous slot -> skip (an LP pull, not a dip).
  * artifact    token reserve below `artifact_frac` x the previous end -> skip (reserve collapse).
  * torn pair   the two vaults push separately, so a pair can mix one tx's SOL with another's token side. A real
                swap barely changes k = sol x tok (fees only); a pair whose k moved more than `k_tol` from the
                previous end is skipped as torn (an LP add/remove moves k too, and those are not dips either).

Pre-N activity (12-04, measure only, never changes a fire): each fire and result carries act5/act10/act20 =
active slots (slots with a vault push) in [N-K, N-1], `watched_slots` = N - first slot seen for the pool (act is
undercounted when this is under K), and `prev_dip_gap` = slots since the pool's previous push that was >= `lo` below
its previous slot end (None = first). The study (`absmove_lead --dip-filters`) had >= 6 of 10 as the best bucket.

Each fire carries `size_lamports` = `size_frac` x the pool's SOL at the fire (Jerome: 0.2% of the pool, no max).

Mid-to-mid tracking: for every fire the trigger later emits a result with the study's own numbers for that trade:
entry = price at the end of N, exit = price at the end of N+hold (carried forward), net = exit/entry - 1 - cost,
and a trap (-100%) if SOL fell to <= `pull_frac` x the end-of-N SOL anywhere in (N, N+hold]. Our own buy and sell
are in those pushes; at 0.2% of the pool that is ~0.4% per leg. Compare with the TRADE line's real fills.
"""
from __future__ import annotations

import collections
from typing import Callable, Optional

ACT_KS = (5, 10, 20)


class DipTrigger:
    def __init__(self, on_fire: Callable[[dict], None], lo: float = 0.20, hi: float = 0.30,
                 min_sol: int = 20 * 10**9, pull_frac: float = 0.5, artifact_frac: float = 0.15,
                 k_tol: float = 0.05, size_frac: float = 0.002, hold: int = 3, cost: float = 0.01,
                 on_result: Optional[Callable[[dict], None]] = None, result_wait_slots: int = 40):
        self.on_fire, self.on_result = on_fire, on_result
        self.lo, self.hi, self.min_sol = lo, hi, min_sol
        self.pull_frac, self.artifact_frac, self.k_tol = pull_frac, artifact_frac, k_tol
        self.size_frac, self.hold, self.cost, self.wait = size_frac, hold, cost, result_wait_slots
        self._cur: dict[str, tuple[int, int, int]] = {}    # pool -> (slot, sol, tok): latest push in the open slot
        self._prev: dict[str, tuple[int, int, int]] = {}   # pool -> (slot, sol, tok): end of the previous active slot
        self._fired: set = set()                           # (pool, slot) already fired
        self._open: dict[str, list[dict]] = {}             # pool -> fires awaiting their mid-to-mid result
        self.mints: dict[str, str] = {}
        self._slots: dict[str, collections.deque] = {}     # pool -> recent distinct active slots
        self._first: dict[str, int] = {}                   # pool -> first slot seen
        self._last_dip: dict[str, int] = {}                # pool -> last slot with a >= lo down push
        self._gap: dict[str, Optional[int]] = {}          # pool -> prev_dip_gap of its latest dip slot
        self.stats = {"pushes": 0, "fires": 0, "skip_pull": 0, "skip_min_sol": 0, "skip_artifact": 0,
                      "skip_torn": 0, "results": 0}

    # -- feed -------------------------------------------------------------------------------------------------
    def on_reserve(self, pool: str, sol: int, tok: int, slot: int) -> Optional[dict]:
        """One consistent (sol, tok) view of `pool` at `slot`. Returns the fire dict if this push fired."""
        if not sol or not tok:
            return None
        self.stats["pushes"] += 1
        cur = self._cur.get(pool)
        if cur is not None and slot < cur[0]:
            return None                                     # a late push from an older slot
        if cur is not None and slot > cur[0]:
            self._close(pool, cur)
        self._cur[pool] = (slot, sol, tok)
        self._first.setdefault(pool, slot)
        dq = self._slots.setdefault(pool, collections.deque(maxlen=64))
        if not dq or dq[-1] != slot:
            dq.append(slot)
        self._track(pool, slot, sol, tok)
        prev = self._prev.get(pool)
        if prev is None or (pool, slot) in self._fired:
            return None
        return self._check(pool, slot, sol, tok, prev)

    def _close(self, pool, cur):
        """Slot cur[0] is over for this pool: its last push is the slot's end price."""
        prev = self._prev.get(pool)
        self._prev[pool] = cur
        for f in self._open.get(pool, ()):
            if f["slot"] == cur[0] and prev is not None:
                f["move_close"] = (cur[1] / cur[2]) / (prev[1] / prev[2]) - 1.0
                f["sol_n"], f["p_n"] = cur[1], cur[1] / cur[2]

    def _check(self, pool, slot, sol, tok, prev):
        ps, pt = prev[1], prev[2]
        k0, k1 = ps * pt, sol * tok
        if abs(k1 / k0 - 1.0) > self.k_tol:
            if sol <= self.pull_frac * ps:
                self.stats["skip_pull"] += 1
            else:
                self.stats["skip_torn"] += 1
            return None
        move = (sol / tok) / (ps / pt) - 1.0
        if -move >= self.lo:
            last = self._last_dip.get(pool)
            if last != slot:
                self._gap[pool] = None if last is None else slot - last
                self._last_dip[pool] = slot
        else:
            return None
        if -move >= self.hi:
            return None
        if sol <= self.pull_frac * ps:
            self.stats["skip_pull"] += 1
            return None
        if tok < self.artifact_frac * pt:
            self.stats["skip_artifact"] += 1
            return None
        if sol < self.min_sol:
            self.stats["skip_min_sol"] += 1
            return None
        self._fired.add((pool, slot))
        self.stats["fires"] += 1
        fire = {"pool": pool, "token_mint": self.mints.get(pool), "slot": slot, "entry_slot": slot + 1,
                "exit_slot": slot + 1 + self.hold, "hold": self.hold, "move_fire": move, "sol": sol, "tok": tok,
                "prev_slot": prev[0], "sol_prev": ps, "tok_prev": pt, "size_lamports": int(self.size_frac * sol)}
        fire.update(self.activity(pool, slot))
        fire["prev_dip_gap"] = self._gap.get(pool)
        self._open.setdefault(pool, []).append(dict(fire, move_close=None, sol_n=sol, p_n=sol / tok,
                                                    min_sol=None, p_exit=None, path={}))
        self.on_fire(dict(fire))
        return fire

    # -- mid-to-mid result per fire --------------------------------------------------------------------------
    def _track(self, pool, slot, sol, tok):
        """Feed later pushes into each open fire: min SOL in (N, N+hold], price carried to the end of N+hold."""
        opens = self._open.get(pool)
        if not opens:
            return
        keep = []
        for f in opens:
            n, end = f["slot"], f["slot"] + self.hold
            if n < slot <= end:
                f["min_sol"] = sol if f["min_sol"] is None else min(f["min_sol"], sol)
                f["p_exit"] = sol / tok
                ms = f["path"].get(slot, (None, sol))[1]
                f["path"][slot] = (sol / tok, min(ms, sol))     # end-of-slot price, min SOL inside the slot
                keep.append(f)
            elif slot > end:
                if f["p_exit"] is None:
                    f["p_exit"] = f["p_n"]                   # nothing traded in the hold: carried forward
                self._emit(f)
            else:
                keep.append(f)
        self._open[pool] = keep

    def _emit(self, f):
        trap = f["min_sol"] is not None and f["min_sol"] <= self.pull_frac * f["sol_n"]
        gross = f["p_exit"] / f["p_n"] - 1.0
        res = {"pool": f["pool"], "slot": f["slot"], "hold": self.hold, "move_fire": f["move_fire"],
               "move_close": f["move_close"],
               "in_band_at_close": (f["move_close"] is not None and self.lo <= -f["move_close"] < self.hi),
               "mid_gross": gross, "mid_net": -1.0 if trap else gross - self.cost, "trap": trap,
               "size_lamports": f["size_lamports"], "prev_dip_gap": f.get("prev_dip_gap"),
               "watched_slots": f.get("watched_slots")}
        res.update({"act%d" % k: f.get("act%d" % k) for k in ACT_KS})
        # 12-05 early take-profit (measure only): mid-to-mid net if sold at the end of N+h, h < hold, price carried
        # forward, -1 if SOL fell to <= pull_frac x end-of-N inside (N, N+h]
        path, p, low = f.get("path") or {}, f["p_n"], None
        for h in range(1, self.hold):
            sl = f["slot"] + h
            if sl in path:
                p = path[sl][0]
                low = path[sl][1] if low is None else min(low, path[sl][1])
            tr = low is not None and low <= self.pull_frac * f["sol_n"]
            res["net_h%d" % h] = -1.0 if tr else p / f["p_n"] - 1.0 - self.cost
        self.stats["results"] += 1
        if self.on_result:
            self.on_result(res)
        return res

    def flush(self, now_slot: int) -> list:
        """Emit results for fires whose pool went quiet past N+hold (no later push to close them)."""
        out = []
        for pool, opens in list(self._open.items()):
            keep = []
            for f in opens:
                if now_slot > f["slot"] + self.hold + self.wait:
                    if f["p_exit"] is None:
                        f["p_exit"] = f["p_n"]
                    out.append(self._emit(f))
                else:
                    keep.append(f)
            self._open[pool] = keep
        return out

    def activity(self, pool: str, slot: int) -> dict:
        """Active slots in [slot-K, slot-1] for K in ACT_KS, and how long the pool has been watched."""
        dq = self._slots.get(pool, ())
        out = {"act%d" % k: sum(1 for x in dq if slot - k <= x < slot) for k in ACT_KS}
        out["watched_slots"] = slot - self._first.get(pool, slot)
        return out

    def forget(self, pool: str) -> None:
        """The pool aged out of the fresh window (its vault subs are dropped)."""
        self._slots.pop(pool, None)
        self._first.pop(pool, None)
        self._last_dip.pop(pool, None)
        self._gap.pop(pool, None)
        self._cur.pop(pool, None)
        self._prev.pop(pool, None)
        self.mints.pop(pool, None)

    def summary(self) -> str:
        s = self.stats
        return ("[dip] pushes=%d fires=%d results=%d skipped: pull=%d min_sol=%d artifact=%d torn=%d"
                % (s["pushes"], s["fires"], s["results"], s["skip_pull"], s["skip_min_sol"], s["skip_artifact"],
                   s["skip_torn"]))


def tracker_feed(tracker, trig: DipTrigger):
    """Glue for the box: after each vault push hits reserve_tracker.ReserveTracker, pass the pool's pair to the
    trigger only when both sides carry the same slot (a pair from two different slots is never a real state)."""
    def on_push(pool: str):
        sol = tracker._sol.get(pool)
        tok = tracker._tok.get(pool)
        if not sol or not tok or sol[1] != tok[1]:
            return None
        return trig.on_reserve(pool, sol[0], tok[0], sol[1])
    return on_push
