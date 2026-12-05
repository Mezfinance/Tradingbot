"""Live early-momentum trigger, MEASURE ONLY (12-05, Jerome: "copy the profitable strategy", then "throw all the
profitable strategies into one pot"). Never trades: fires and results are logged for the pot summary.

Study basis (`research/tenx/copybot.py`, flows-cache, 1,704 pools): the profitable cross-pool bots buy young pools
whose price rose 5-20% over the last 10 slots; that bucket (pool age <= 30 s, +5..+20%) paid in both halves at
holds 30-40 (+2..+5% median at 0.3% of pool SOL, after a 1% round trip). Untouched pools, mid-to-mid, and v1 of the
study under-counted LP pulls, so this run only measures (v2 / step 17 re-checks with pulls counted).

Same feed and shape as dip_trigger / clock_trigger (`on_reserve(pool, sol, tok, slot)` per consistent vault pair,
`flush(now_slot)`, `forget(pool)`, `mints`), so it joins the DipFeed through clock_trigger.Fanout.

Rule, rebuilt online from the study:
  * age = seconds since the feed started watching the pool (`age_of(pool)`, DipFeed.age_s; the feed admits a pool
    a few seconds after creation, so live age runs a little behind the study's age since the first tx: logged).
  * move = price now / price at the end of the last active slot <= slot - `lookback` (10) - 1.
  * fire on the first push in slot N with age <= `max_age_s`, lo < move <= hi and pool SOL >= `min_sol`; the pair
    must not be a pull (SOL <= `pull_frac` x the previous end) or an artifact (token < `artifact_frac` x previous).
  * one position per pool for this strategy: no new fire until the longest hold has ended.
Result per fire (all holds in one record): entry = price at the end of N+1, exit_h = end of N+1+h, mid_net_h =
exit/entry - 1 - cost, -100% if pool SOL fell to <= pull_frac x the SOL at N anywhere in (N, N+1+h]. Entry / exit
SOL are logged so the summary can price 0.3% / 0.5% of pool SOL with constant-product impact.
"""
from __future__ import annotations

import collections
from typing import Callable, Optional


class MomTrigger:
    def __init__(self, on_fire: Callable[[dict], None], max_age_s: float = 30.0, lo: float = 0.05,
                 hi: float = 0.20, lookback: int = 10, holds=(20, 30, 40), min_sol: int = 20 * 10**9,
                 pull_frac: float = 0.5, artifact_frac: float = 0.15, cost: float = 0.01,
                 on_result: Optional[Callable[[dict], None]] = None, result_wait_slots: int = 30,
                 mints: Optional[dict] = None, age_of: Optional[Callable[[str], Optional[float]]] = None):
        self.on_fire, self.on_result, self.age_of = on_fire, on_result, age_of
        self.max_age, self.lo, self.hi, self.lookback = max_age_s, lo, hi, lookback
        self.holds = tuple(sorted(holds))
        self.min_sol, self.pull_frac, self.artifact_frac, self.cost = min_sol, pull_frac, artifact_frac, cost
        self.wait = result_wait_slots
        self.mints = {} if mints is None else mints
        self._cur: dict[str, tuple] = {}                   # pool -> (slot, sol, tok) latest push
        self._ends: dict[str, collections.deque] = {}      # pool -> closed active slots (slot, sol, tok)
        self._busy: dict[str, int] = {}                    # pool -> last slot of the open position
        self._open: dict[str, list] = {}
        self.stats = {"pushes": 0, "fires": 0, "results": 0, "skip_pull": 0, "skip_min_sol": 0,
                      "skip_artifact": 0, "skip_old": 0}

    def on_reserve(self, pool: str, sol: int, tok: int, slot: int) -> Optional[dict]:
        if not sol or not tok:
            return None
        self.stats["pushes"] += 1
        cur = self._cur.get(pool)
        if cur is not None and slot < cur[0]:
            return None
        if cur is not None and slot > cur[0]:
            self._ends.setdefault(pool, collections.deque(maxlen=self.lookback + 30)).append(cur)
        self._cur[pool] = (slot, sol, tok)
        self._track(pool, slot, sol, tok)
        if slot <= self._busy.get(pool, -1):
            return None
        ends = self._ends.get(pool)
        if not ends:
            return None
        prev = ends[-1]
        ref = None
        for e in reversed(ends):
            if e[0] <= slot - self.lookback:
                ref = e
                break
        if ref is None:
            return None
        move = (sol / tok) / (ref[1] / ref[2]) - 1.0
        if not (self.lo < move <= self.hi):
            return None
        age = self.age_of(pool) if self.age_of else None
        if age is None or age > self.max_age:
            self.stats["skip_old"] += 1
            return None
        if sol <= self.pull_frac * prev[1]:
            self.stats["skip_pull"] += 1
            return None
        if tok < self.artifact_frac * prev[2]:
            self.stats["skip_artifact"] += 1
            return None
        if sol < self.min_sol:
            self.stats["skip_min_sol"] += 1
            return None
        n = slot
        last = n + 1 + self.holds[-1]
        self._busy[pool] = last
        self.stats["fires"] += 1
        fire = {"pool": pool, "token_mint": self.mints.get(pool), "slot": n, "entry_slot": n + 1,
                "exit_slots": {str(h): n + 1 + h for h in self.holds}, "age_s": round(age, 2),
                "move10": round(move, 4), "ref_slot": ref[0], "sol": sol, "tok": tok}
        self._open.setdefault(pool, []).append({
            "fire": fire, "n": n, "sol_n": sol, "p_entry": None, "sol_entry": None, "min_sol": None,
            "p_exit": {}, "sol_exit": {}, "trap": {}, "last": (sol, tok)})
        self.on_fire(dict(fire))
        return fire

    def _track(self, pool, slot, sol, tok):
        opens = self._open.get(pool)
        if not opens:
            return
        keep = []
        for f in opens:
            n = f["n"]
            if slot > n + 1 and f["p_entry"] is None:            # nothing traded after N up to N+1: carry
                f["p_entry"], f["sol_entry"] = f["last"][0] / f["last"][1], f["last"][0]
            for h in self.holds:                                  # exits whose slot has passed: carry the last state
                ex = n + 1 + h
                if slot > ex and str(h) not in f["p_exit"]:
                    f["p_exit"][str(h)], f["sol_exit"][str(h)] = f["last"][0] / f["last"][1], f["last"][0]
                    f["trap"][str(h)] = f["min_sol"] is not None and f["min_sol"] <= self.pull_frac * f["sol_n"]
            if slot > n:
                f["min_sol"] = sol if f["min_sol"] is None else min(f["min_sol"], sol)
            if slot == n:
                f["sol_n"] = sol
            f["last"] = (sol, tok)
            if slot > n + 1 + self.holds[-1]:
                self._emit(f)
            else:
                keep.append(f)
        self._open[pool] = keep

    def _emit(self, f):
        sol, tok = f["last"]
        if f["p_entry"] is None:
            f["p_entry"], f["sol_entry"] = sol / tok, sol
        trap_any = f["min_sol"] is not None and f["min_sol"] <= self.pull_frac * f["sol_n"]
        res = dict(f["fire"])
        res.update({"p_entry": f["p_entry"], "sol_entry": f["sol_entry"], "mid_net": {}, "sol_exit": {},
                    "trap": {}})
        for h in self.holds:
            k = str(h)
            if k not in f["p_exit"]:                              # feed ended before the exit: last state
                f["p_exit"][k], f["sol_exit"][k] = sol / tok, sol
                f["trap"][k] = trap_any
            gross = f["p_exit"][k] / f["p_entry"] - 1.0
            res["trap"][k] = bool(f["trap"][k])
            res["mid_net"][k] = -1.0 if f["trap"][k] else gross - self.cost
            res["sol_exit"][k] = f["sol_exit"][k]
        self.stats["results"] += 1
        if self.on_result:
            self.on_result(res)
        return res

    def flush(self, now_slot: int) -> list:
        out = []
        for pool, opens in list(self._open.items()):
            keep = []
            for f in opens:
                if now_slot > f["n"] + 1 + self.holds[-1] + self.wait:
                    out.append(self._emit(f))
                else:
                    keep.append(f)
            self._open[pool] = keep
        return out

    def forget(self, pool: str) -> None:
        for f in self._open.pop(pool, []):
            self._emit(f)
        for d in (self._cur, self._ends, self._busy):
            d.pop(pool, None)

    def summary(self) -> str:
        s = self.stats
        return ("[mom] pushes=%d fires=%d results=%d skipped: old=%d pull=%d min_sol=%d artifact=%d" % (
            s["pushes"], s["fires"], s["results"], s["skip_old"], s["skip_pull"], s["skip_min_sol"],
            s["skip_artifact"]))
