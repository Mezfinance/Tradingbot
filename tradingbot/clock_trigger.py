"""Live clock-buys trigger, MEASURE ONLY (12-04, Jerome approved): fire when a pool's last four legs are evenly
spaced BUY legs whose median move is >= `lo`, land at N+1, hold 3. `lo` defaults to 2% (Jerome 12-04: log every
predicted leg of 2%+ with its size `pred_impact`, so the cutoff (2/3/4/5%) is picked later from the live log).

Study basis (`wash_rhythm --size`, 5,584 pools, rug guard on): `clock buys` with a predicted leg of 5%+ made
+5.8% mean / +6.1% median at hold 3 after the 1% round trip (n 99, 34 pools, 91 in one file). Mid-to-mid on
untouched pools, and close to the up-move momentum that failed on real fills, so this run only logs.

Same feed and shape as dip_trigger.DipTrigger (one call per consistent vault pair, `on_reserve(pool, sol, tok,
slot)`), so both run on one DipFeed through `Fanout` without touching the dip trigger.

Study rule (wash_rhythm.pool_fires 'clock buys' + predicted_impact), rebuilt online:
  * a leg = an active slot whose end price differs from the previous active slot's end price; up if higher.
  * at the close of leg slot e: the last 4 legs are all up, their 3 gaps are >= 1 and within 1 slot of each
    other, g = the middle gap; the predicted next buy lands at e + g, so the decision slot is n = e + g - 1.
  * predicted impact = median move of those 4 legs; fire only if >= lo.
  * the study fires only if no new leg came in (e, n]; logged per fire as `leg_between` (filled in by the result).
Live timing: for g = 1 (n = e) the trigger fires EARLY on the first push inside slot e that makes the rule hold
(the dip trigger's approach: waiting for e to close would miss e+1); `move_close` later shows the leg's real size.
For g >= 2 it waits for the global slot (the feed's highest slot seen, passed in by `flush`) to reach n and fires
then, if the pool has had no price change since e. A pool's open slot also counts as closed once the global slot
has moved past it (a quiet pool would otherwise close a slot only at its next push, too late).

Rug guard (same as the dip trigger and the study): SOL at the fire >= `min_sol`; a push with SOL <= `pull_frac` x
the previous end is a pull (never a leg, no fire); token reserve under `artifact_frac` x the previous end is an
artifact; a pair whose k = sol x tok moved more than `k_tol` is torn (not a leg). Result per fire: entry = price at
the end of n, exit = end of n + hold, mid_net = exit/entry - 1 - cost, -100% if SOL fell to <= `pull_frac` x the
end-of-n SOL anywhere in (n, n + hold]. There is no executor hook here: fires are logged, never traded.
"""
from __future__ import annotations

import collections
import statistics
from typing import Callable, Optional

EPS = 1e-7


class ClockTrigger:
    def __init__(self, on_fire: Callable[[dict], None], lo: float = 0.02, min_sol: int = 20 * 10**9,
                 pull_frac: float = 0.5, artifact_frac: float = 0.15, k_tol: float = 0.05, hold: int = 3,
                 cost: float = 0.01, on_result: Optional[Callable[[dict], None]] = None,
                 result_wait_slots: int = 40, mints: Optional[dict] = None):
        self.on_fire, self.on_result = on_fire, on_result
        self.lo, self.min_sol, self.pull_frac, self.artifact_frac = lo, min_sol, pull_frac, artifact_frac
        self.k_tol, self.hold, self.cost, self.wait = k_tol, hold, cost, result_wait_slots
        self.mints = {} if mints is None else mints
        self._cur: dict[str, tuple] = {}                   # pool -> (slot, sol, tok) latest push in the open slot
        self._prev: dict[str, tuple] = {}                  # pool -> end of the previous active slot
        self._legs: dict[str, collections.deque] = {}      # pool -> recent legs (slot, sign, move)
        self._pending: dict[str, dict] = {}                # pool -> prediction waiting for the global slot to reach n
        self._fired: set = set()                           # (pool, n)
        self._open: dict[str, list] = {}                   # pool -> fires awaiting their result
        self._closed: dict[str, int] = {}                  # pool -> last slot already closed (by the global slot)
        self.stats = {"pushes": 0, "fires": 0, "fires_g1": 0, "results": 0, "skip_pull": 0, "skip_min_sol": 0,
                      "skip_artifact": 0, "skip_torn": 0, "stale": 0}

    # -- feed -------------------------------------------------------------------------------------------------
    def on_reserve(self, pool: str, sol: int, tok: int, slot: int) -> Optional[dict]:
        if not sol or not tok:
            return None
        self.stats["pushes"] += 1
        cur = self._cur.get(pool)
        if cur is not None and slot < cur[0]:
            return None
        if cur is not None and slot > cur[0] and self._closed.get(pool) != cur[0]:
            self._close(pool, cur)
        self._cur[pool] = (slot, sol, tok)
        self._track(pool, slot, sol, tok)
        pend = self._pending.get(pool)
        if pend is not None and slot > pend["leg_slot"] and abs((sol / tok) / (pend["sol"] / pend["tok"]) - 1) >= EPS:
            self._pending.pop(pool)                        # a new leg before n: the study would not fire
            self.stats["stale"] += 1
        prev = self._prev.get(pool)
        if prev is None:
            return None
        return self._early(pool, slot, sol, tok, prev)

    def _leg(self, prev, sol, tok):
        """(sign, move) of a pair against the previous end, or None if no move / torn / pull / artifact."""
        ps, pt = prev[1], prev[2]
        if abs((sol * tok) / (ps * pt) - 1.0) > self.k_tol:
            return "pull" if sol <= self.pull_frac * ps else "torn"
        if tok < self.artifact_frac * pt:
            return "artifact"
        move = (sol / tok) / (ps / pt) - 1.0
        if abs(move) < EPS:
            return None
        return (1 if move > 0 else -1, abs(move))

    def _close(self, pool, cur):
        prev = self._prev.get(pool)
        self._prev[pool] = cur
        for f in self._open.get(pool, ()):
            if f["leg_slot"] == cur[0] and f["move_close"] is None and prev is not None:
                f["move_close"] = (cur[1] / cur[2]) / (prev[1] / prev[2]) - 1.0
            if f["n"] == cur[0]:
                f["sol_n"], f["p_n"] = cur[1], cur[1] / cur[2]
        if prev is None:
            return
        lg = self._leg(prev, cur[1], cur[2])
        if not isinstance(lg, tuple):
            return
        dq = self._legs.setdefault(pool, collections.deque(maxlen=8))
        dq.append((cur[0], lg[0], lg[1]))
        for f in self._open.get(pool, ()):
            if f["n"] < cur[0] <= f["n"] + self.hold and f["first_leg"] is None:
                f["first_leg"] = (lg[0], lg[1])            # the first leg after n inside the hold
            if f["leg_slot"] < cur[0] <= f["n"]:
                f["leg_between"] = True
        rule = self._rule(list(dq))
        if rule and rule["g"] >= 2 and (pool, cur[0] + rule["g"] - 1) not in self._fired:
            self._pending[pool] = dict(rule, leg_slot=cur[0], sol=cur[1], tok=cur[2], prev=prev)

    def _rule(self, legs):
        """The study's clock-buys test on the last 4 legs: {g, pred, legs} or None."""
        if len(legs) < 4:
            return None
        last = legs[-4:]
        if any(x[1] <= 0 for x in last):
            return None
        sl = [x[0] for x in last]
        gaps = [b - a for a, b in zip(sl, sl[1:])]
        if min(gaps) < 1 or max(gaps) - min(gaps) > 1:
            return None
        pred = statistics.median(x[2] for x in last)
        if pred < self.lo:
            return None
        return {"g": int(statistics.median(gaps)), "pred": pred, "legs": [round(x[2], 5) for x in last],
                "gaps": gaps}

    def _early(self, pool, slot, sol, tok, prev):
        """g = 1: fire inside the leg slot itself, on its first push that completes the rule."""
        if (pool, slot) in self._fired:
            return None
        lg = self._leg(prev, sol, tok)
        if lg == "pull":
            self.stats["skip_pull"] += 1
            return None
        if not isinstance(lg, tuple) or lg[0] <= 0:
            return None
        legs = list(self._legs.get(pool, ())) + [(slot, lg[0], lg[1])]
        rule = self._rule(legs)
        if not rule or rule["g"] != 1:
            return None
        return self._fire(pool, slot, slot, sol, tok, prev, rule, early=True)

    def _fire(self, pool, leg_slot, n, sol, tok, prev, rule, early):
        if sol <= self.pull_frac * prev[1]:
            self.stats["skip_pull"] += 1
            return None
        if tok < self.artifact_frac * prev[2]:
            self.stats["skip_artifact"] += 1
            return None
        if sol < self.min_sol:
            self.stats["skip_min_sol"] += 1
            return None
        self._fired.add((pool, n))
        self.stats["fires"] += 1
        if rule["g"] == 1:
            self.stats["fires_g1"] += 1
        fire = {"pool": pool, "token_mint": self.mints.get(pool), "leg_slot": leg_slot, "slot": n,
                "entry_slot": n + 1, "exit_slot": n + 1 + self.hold, "hold": self.hold, "g": rule["g"],
                "gaps": rule["gaps"], "pred_impact": rule["pred"], "legs": rule["legs"], "early": early,
                "sol": sol, "tok": tok, "sol_prev": prev[1], "tok_prev": prev[2]}
        self._open.setdefault(pool, []).append(dict(fire, n=n, move_close=None, sol_n=sol, p_n=sol / tok,
                                                    min_sol=None, p_exit=None, first_leg=None,
                                                    leg_between=False))
        self.on_fire(dict(fire))
        return fire

    # -- global slot: fire g >= 2 predictions, emit finished results -----------------------------------------
    def flush(self, now_slot: int) -> list:
        for pool, cur in list(self._cur.items()):          # the feed has moved past this pool's open slot:
            if cur[0] < now_slot and self._closed.get(pool) != cur[0]:   # close it now, not at its next push
                self._close(pool, cur)
                self._closed[pool] = cur[0]
        for pool, p in list(self._pending.items()):
            n = p["leg_slot"] + p["g"] - 1
            if now_slot >= n:
                self._pending.pop(pool)
                if now_slot > n + 1:
                    self.stats["stale"] += 1               # the feed lagged past the decision slot
                    continue
                self._fire(pool, p["leg_slot"], n, p["sol"], p["tok"], p["prev"], p, early=False)
        out = []
        for pool, opens in list(self._open.items()):
            keep = []
            for f in opens:
                if now_slot > f["n"] + self.hold + self.wait:
                    out.append(self._emit(f))
                else:
                    keep.append(f)
            self._open[pool] = keep
        return out

    def _track(self, pool, slot, sol, tok):
        opens = self._open.get(pool)
        if not opens:
            return
        keep = []
        for f in opens:
            n, end = f["n"], f["n"] + self.hold
            if n < slot <= end:
                f["min_sol"] = sol if f["min_sol"] is None else min(f["min_sol"], sol)
                f["p_exit"] = sol / tok
                keep.append(f)
            elif slot > end:
                self._emit(f)
            else:
                if slot == n:
                    f["sol_n"], f["p_n"] = sol, sol / tok      # latest push in n = end of n so far
                keep.append(f)
        self._open[pool] = keep

    def _emit(self, f):
        if f["p_exit"] is None:
            f["p_exit"] = f["p_n"]                             # nothing traded in the hold: carried forward
        trap = f["min_sol"] is not None and f["min_sol"] <= self.pull_frac * f["sol_n"]
        gross = f["p_exit"] / f["p_n"] - 1.0
        fl = f["first_leg"]
        res = {"pool": f["pool"], "slot": f["slot"], "leg_slot": f["leg_slot"], "g": f["g"], "hold": self.hold,
               "pred_impact": f["pred_impact"], "early": f["early"], "move_close": f["move_close"],
               "leg_between": f["leg_between"], "next_leg_up": bool(fl and fl[0] > 0),
               "next_leg_move": (fl[1] * fl[0]) if fl else None,
               "mid_gross": gross, "mid_net": -1.0 if trap else gross - self.cost, "trap": trap}
        self.stats["results"] += 1
        if self.on_result:
            self.on_result(res)
        return res

    def forget(self, pool: str) -> None:
        for d in (self._cur, self._prev, self._legs, self._pending, self._closed):
            d.pop(pool, None)

    def summary(self) -> str:
        s = self.stats
        return ("[clock] pushes=%d fires=%d (g1 early %d) results=%d stale=%d skipped: pull=%d min_sol=%d "
                "artifact=%d" % (s["pushes"], s["fires"], s["fires_g1"], s["results"], s["stale"], s["skip_pull"],
                                 s["skip_min_sol"], s["skip_artifact"]))


class Fanout:
    """Feeds one DipFeed's pairs to several triggers (dip first, unchanged). `mints` is the first trigger's dict,
    shared with the others, so DipFeed.watch's mint lands in all of them."""

    def __init__(self, *trigs):
        self.trigs = trigs
        self.mints = trigs[0].mints
        for t in trigs[1:]:
            t.mints = self.mints

    def on_reserve(self, pool, sol, tok, slot):
        out = None
        for t in self.trigs:
            r = t.on_reserve(pool, sol, tok, slot)
            out = out or r
        return out

    def flush(self, now_slot):
        out = []
        for t in self.trigs:
            out += t.flush(now_slot) or []
        return out

    def forget(self, pool):
        for t in self.trigs:
            t.forget(pool)

    def summary(self):
        return " || ".join(t.summary() for t in self.trigs)
