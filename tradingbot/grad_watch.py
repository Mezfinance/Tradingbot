"""Graduation sniper, MEASURE mode (12-16, Jerome: "let's build the graduation sniper on the box"). Never sends a
transaction.

Backtest basis: research/creationbuy/gradsnipe.py on 80 real pump.fun migrations (flows-grad.jsonl): enter in the
migration slot C behind about half of the other slot-C txs (our live landing, "N+0.5"), sell at the end of C+3
(hold 4 slots), 1% cost: +3.4% mean / +1.9% median, 68% win, every half positive. LP is burned on a migration, so
no pulls.

What it does, on the shred consumer's top-level stream `on_tx(slot, account_keys, instructions, fee_payer)` (the
same tap creation_watch.py uses, on the dip runner's ONE proxy connection; the proxy serves one subscriber):
  * spots pump.fun `migrate` / `migrate_v2` instructions (pump IDL, pump-fun/pump-public-docs idl/pump.json,
    read 12-16): program 6EF8rr..., disc 9beae792ec9ea21e (v1: 2 mint, 9 pool, 15 lp_mint, 17 base vault,
    18 quote vault; quote = WSOL) and bbcb121fceedfe29 (v2: 2 base_mint, 3 quote_mint, 10 pool, 15 lp_mint,
    17/18 vaults);
  * records slot C, wall time, stream position, ms into slot C, ms left in slot C (until C+1's first tx);
  * follows every top-level pumpswap swap on that pool through slot C+FOLLOW_SLOTS in stream order: buy/sell,
    v1/v2, payer, and the instruction amounts (pump_amm IDL: buy = base_amount_out, max_quote_amount_in;
    buy_exact_quote_in = spendable_quote_in, min_base_amount_out; sell = base_amount_in, min_quote_amount_out),
    so the summary can replay the queue on constant-product reserves and price would-be fills;
  * VERIFY_DELAY_S later, on a background thread: getTransaction of the pool's oldest signature (research key):
    the migration tx must be in slot C and its post token balances must put the decoded vaults on the decoded
    mints. This checks the decode on live data and gives the exact seed reserves (SOL, tokens).
  * times itself: mean / p99 / max microseconds spent inside on_tx per transaction, in the minute summary line,
    so the cost to the dip runner's stream thread is measured, not assumed.

Nothing slow runs on the stream thread: records go on a queue; the writer + verify thread does the file writes and
RPC. Box: copied flat into /root/ls/prev2/ beside the runner; `grad_patch.sh` adds `--grad 1` to the runner.
Summary: python grad_watch.py summary grad-events.jsonl [--sol 0.5,1,2] [--fee-bps 0] [--cost 1]
"""
from __future__ import annotations

import gc
import json
import os
import queue
import socket
import statistics
import sys
import threading
import time
import urllib.request
from collections import Counter

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
WSOL = "So11111111111111111111111111111111111111112"
MIGRATE = bytes.fromhex("9beae792ec9ea21e")
MIGRATE_V2 = bytes.fromhex("bbcb121fceedfe29")
# v1 has no quote_mint account (quote is WSOL); v2 carries it at 3
LAYOUT = {MIGRATE: {"v": 1, "base": 2, "quote": None, "pool": 9, "lp": 15, "bvault": 17, "qvault": 18},
          MIGRATE_V2: {"v": 2, "base": 2, "quote": 3, "pool": 10, "lp": 15, "bvault": 17, "qvault": 18}}
# pump_amm swap discriminators -> (side, kind). Account 0 pool, 3 base mint, 4 quote mint on every one.
SWAPS = {bytes.fromhex("66063d1201daebea"): ("buy", "base_out"),     # buy: base_amount_out, max_quote_amount_in
         bytes.fromhex("b817ee6167c5d33d"): ("buy", "base_out"),     # buy_v2
         bytes.fromhex("c62e1552b4d9e870"): ("buy", "quote_in"),     # buy_exact_quote_in: spendable, min_base_out
         bytes.fromhex("c2ab1c46684d5b2f"): ("buy", "quote_in"),     # buy_exact_quote_in_v2
         bytes.fromhex("33e685a4017f83ad"): ("sell", "base_in"),     # sell: base_amount_in, min_quote_amount_out
         bytes.fromhex("5df6823ce7e940b2"): ("sell", "base_in")}     # sell_v2
COMPUTE_BUDGET = "ComputeBudget111111111111111111111111111111"
SYSTEM = "11111111111111111111111111111111"
# Jito's 8 public tip accounts + Helius Sender's (creation_probe.SENDER_TIPS). A transfer to one = a paid tip.
TIP_ACCOUNTS = frozenset([
    "96gYZGLnJYVFmbjzopPSU6QiEV5fGqZNyN9nmNhvrZU5", "HFqU5x63VTqvQss8hp11i4wVV8bD44PvwucfZ2bU7gRe",
    "Cw8CFyM9FkoMi7K7Crf6HNQqf4uEMzpKw6QNghXLvLkY", "ADaUMid9yfUytqMBgopwjb2DTLSokTSzL1zt6iGPaS49",
    "DfXygSm4jCyNCybVYYK6DwvWqjKee8pbDmJGcLWNDXjh", "ADuUkR4vqLUMWXxW9gh6D6L8pMSawimctcNZ5pGwDcEt",
    "DttWaMuVvTiduZRnguLF7jNxTgiMBZ1hyAumKUiL2KRL", "3AVi9Tg9Uo68tJfuvoKvqKNWKkC5wPdSSdeBnizKZ6jT",
    "4ACfpUFoaSD9bfPdeu6DBt89gB6ENTeHBXCAi87NhDEE", "D2L6yPZ2FmmmTKPgzaMKdhu6EWZcTpLy1Vhx8uvZe7NZ",
    "9bnz4RShgq1hAnLnZbP8kbgBg1kEmcJBYQq3gQbmnSta", "5VY91ws6B2hMmBFRsXkoAAdsPHBJwRfBht4DXox3xkwn",
    "2nyhqdwKcJZR2vcqCyrYsaPVdAnFoJjiksCXJ7hfEYgD", "2q5pghRs6arqVjRvT5gfgWfWcHWmw1ZuCzphgd5KfWGJ",
    "wyvPkWjVZz1M8fHQnMMCDTQDbkManefNNhweYk5WkcF", "3KCKozbAaF75qEU33jtzozcJ29yJuaLJTy2jFdzUY8bT",
    "4vieeGHPYPG2MmyPRcYjdiDmmhN3ww7hsFNap8pVN3Ey", "4TQLFNWK8AovT1gFvda5jfw2oJeRMKEmw7aH6MGBJ3or"])
FWD_REPEATS = os.environ.get("GRAD_FWD_REPEATS", "1") != "0"   # 01-01: forward repeat migrate attempts (r 1)
FOLLOW_SLOTS = 5               # follow the queue through C+5 (hold 4 sells at the end of C+3 / front of C+4)
VERIFY_DELAY_S = 20.0
SUMMARY_S = 60.0
# 12-17 shred-fed graduation trigger (Jerome: 'that was what we were supposed to be building'): every top-level pump
# curve buy seen in shreds is forwarded to grad_arm on 127.0.0.1:GRAD_SHRED_PORT (UDP, one sendto, no reply); the
# proxy serves one subscriber, so grad_arm can't read shreds itself. 0 = off.
SHRED_PORT = int(os.environ.get("GRAD_SHRED_PORT", "47311") or 0)
# 12-17 (box: a race fired from WS with 0 shred buys seen on that curve = the completing buy came through a router's
# CPI, invisible to a top-level decode): grad_arm writes the curves it watches (one per line) to this file; any tx
# that lists one of them among its account keys WITHOUT a top-level pump instruction is forwarded as a 'touch'
# (curve, slot, position, top-level programs). Reloaded at most once a second (mtime check). '' = off.
WATCH_FILE = os.environ.get("GRAD_WATCH_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                             "grad-watched.txt"))
WATCH_RELOAD_S = 1.0
# pump curve buys (pump IDL, idl/pump.json read 12-17): disc -> (bonding_curve idx, mint idx, user idx, kind)
# kind 'tok' = arg0 token amount (+ arg1 max_sol_cost), 'sol' = arg0 spendable SOL in (+ arg1 min_tokens_out)
CURVE_BUYS = {bytes.fromhex("66063d1201daebea"): (3, 2, 6, "tok"),     # buy
              bytes.fromhex("b817ee6167c5d33d"): (10, 1, 13, "tok"),   # buy_v2
              bytes.fromhex("07051dc4f5176550"): (5, 1, 8, "tok"),     # buy_v3
              bytes.fromhex("38fc74089edfcd5f"): (3, 2, 6, "sol"),     # buy_exact_sol_in
              bytes.fromhex("c2ab1c46684d5b2f"): (10, 1, 13, "sol"),   # buy_exact_quote_in_v2
              bytes.fromhex("e1f7501ed5b38488"): (5, 1, 8, "sol")}     # buy_exact_quote_in_v3


def decode_migrate(program_id, accts, data, account_keys):
    """One top-level instruction -> migration dict, 'unreadable', or None if it is not a pump.fun migrate."""
    if program_id != PUMP or data is None or len(data) < 8:
        return None
    lay = LAYOUT.get(bytes(data[:8]))
    if lay is None:
        return None
    try:
        k = lambda i: account_keys[accts[i]]  # noqa: E731
        base = k(lay["base"])
        quote = k(lay["quote"]) if lay["quote"] is not None else WSOL
        return {"v": lay["v"], "pool": k(lay["pool"]), "mint": base, "quote_mint": quote, "lp_mint": k(lay["lp"]),
                "base_vault": k(lay["bvault"]), "quote_vault": k(lay["qvault"])}
    except (IndexError, TypeError, KeyError):
        return "unreadable"            # accounts behind a lookup table we can't resolve


def decode_curve_buy(accts, data, account_keys):
    """Top-level pump curve buy -> {curve, mint, user, kind, a0, a1}, 'unreadable', or None."""
    if data is None or len(data) < 24:
        return None
    lay = CURVE_BUYS.get(bytes(data[:8]))
    if lay is None:
        return None
    try:
        k = lambda i: account_keys[accts[i]]  # noqa: E731
        return {"curve": k(lay[0]), "mint": k(lay[1]), "user": k(lay[2]), "kind": lay[3],
                "a0": int.from_bytes(bytes(data[8:16]), "little"), "a1": int.from_bytes(bytes(data[16:24]), "little")}
    except (IndexError, TypeError, KeyError):
        return "unreadable"


def tx_fees(account_keys, instructions):
    """-> [cu_price micro-lamports/CU, cu_limit, tip lamports to known Jito/Sender tip accounts] of one tx.
    ComputeBudget: SetComputeUnitLimit = 0x02 + u32, SetComputeUnitPrice = 0x03 + u64. System transfer = u32 2 + u64."""
    price, limit, tip = 0, None, 0
    for program_id, accts, data in instructions:
        if data is None:
            continue
        if program_id == COMPUTE_BUDGET and len(data) >= 5:
            if data[0] == 3 and len(data) >= 9:
                price = int.from_bytes(bytes(data[1:9]), "little")
            elif data[0] == 2:
                limit = int.from_bytes(bytes(data[1:5]), "little")
        elif (program_id == SYSTEM and len(data) >= 12 and bytes(data[:4]) == b"\x02\0\0\0" and len(accts) >= 2):
            try:
                if account_keys[accts[1]] in TIP_ACCOUNTS:
                    tip += int.from_bytes(bytes(data[4:12]), "little")
            except (IndexError, TypeError, KeyError):
                pass
    return [price, limit, tip]


def decode_swap(accts, data, account_keys):
    """Top-level pumpswap instruction on a pool we follow -> (pool, side, kind, a1, a2), or None."""
    if data is None or len(data) < 24:
        return None
    sw = SWAPS.get(bytes(data[:8]))
    if sw is None:
        return None
    try:
        pool = account_keys[accts[0]]
    except (IndexError, TypeError, KeyError):
        return None
    a1 = int.from_bytes(bytes(data[8:16]), "little")
    a2 = int.from_bytes(bytes(data[16:24]), "little")
    return pool, sw[0], sw[1], a1, a2


class GradWatch:
    """Feed it every transaction the consumer sees (`on_tx`). It never touches the consumer's own state, and does
    no I/O on the calling thread: `write` is called from `run_background`'s thread."""

    def __init__(self, write, fetch_tx=None, clock=time.time, log=print, on_migrate=None):
        self.write, self.fetch_tx, self.clock, self.log = write, fetch_tx, clock, log
        self.on_migrate = on_migrate   # armed-mode hook (step 2): called on the stream thread with the event
        self._fwd = None
        if SHRED_PORT:
            try:
                self._fwd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self._fwd.setblocking(False)
            except OSError:
                self._fwd = None
        self._watched: frozenset = frozenset()   # curves grad_arm watches (GRAD_WATCH_FILE), for CPI 'touch' forwards
        self._w_mtime, self._w_chk = None, 0.0
        self.slot_first = {}
        self.slot_n = Counter()
        self.top_slot = -1
        self.open = {}                 # pool -> event until C+FOLLOW_SLOTS has passed
        self.n = Counter()
        self.q = queue.Queue()
        self._verify = []              # (due, event)
        self._t_us = []                # per-tx microseconds inside on_tx, this minute
        self._last_summary = clock()
        # 12-16 the first box minute line showed hook max 30,599 us (mean 2.8). To tell our code from the process's
        # own pauses: a gc callback times every collection (any thread), and each hook call over SLOW_US records
        # whether a collection ran inside it.
        self._gc_seq, self._gc_t0, self._gc_ms, self._gc_max = 0, None, [], (0.0, None)
        self._slow = []                # (us, gc ran inside, gc ms inside, n instructions)
        gc.callbacks.append(self._gc_cb)

    SLOW_US = 5000

    def _gc_cb(self, phase, info):
        if phase == "start":
            self._gc_t0 = time.perf_counter()
        elif self._gc_t0 is not None:
            ms = (time.perf_counter() - self._gc_t0) * 1000
            self._gc_t0 = None
            self._gc_seq += 1
            self._gc_ms.append(ms)
            self._last_gc_ms = ms
            if ms > self._gc_max[0]:
                self._gc_max = (ms, info.get("generation"))

    # -- stream thread ---------------------------------------------------------------------------------------
    def on_tx(self, slot, account_keys, instructions, fee_payer=None):
        t0 = time.perf_counter()
        g0 = self._gc_seq
        try:
            self._on_tx(slot, account_keys, instructions, fee_payer)
        except Exception as e:         # never break the consumer's thread
            self.n["errors"] += 1
            if self.n["errors"] <= 5:
                self.q.put(("log", "[grad] error %r" % (e,)))
        us = (time.perf_counter() - t0) * 1e6
        self._t_us.append(us)
        if us > self.SLOW_US:
            gcd = self._gc_seq != g0
            self._slow.append((round(us), gcd, round(getattr(self, "_last_gc_ms", 0.0), 1) if gcd else 0.0,
                               len(instructions or ())))

    def _on_tx(self, slot, account_keys, instructions, fee_payer):
        now = self.clock()
        if slot not in self.slot_first:
            self.slot_first[slot] = now
            self._on_new_slot(slot, now)
        self.slot_n[slot] += 1
        self.n["txs"] += 1
        if self._fwd is not None and WATCH_FILE and now - self._w_chk >= WATCH_RELOAD_S:
            self._reload_watched(now)
        top_pump = False
        for program_id, accts, data in instructions:
            if program_id == PUMP:
                top_pump = True
            if program_id == PUMP and self._fwd is not None:
                b = decode_curve_buy(accts, data, account_keys)
                if b == "unreadable":
                    self.n["curve_buy_unreadable"] += 1
                elif b is not None:
                    self.n["curve_buys"] += 1
                    b.update(k="cb", s=slot, w=round(now, 4), n=self.slot_n[slot],
                             ms=round(1000 * (now - self.slot_first[slot]), 1))
                    self._send(b)
                    continue
            if program_id == PUMP:
                m = decode_migrate(program_id, accts, data, account_keys)
                if m is None:
                    continue
                if m == "unreadable":
                    self.n["migrate_unreadable"] += 1
                    continue
                self._migration(m, slot, now, fee_payer if fee_payer is not None else
                                (account_keys[0] if account_keys else None), tx_fees(account_keys, instructions))
            elif program_id == PUMP_AMM and self.open:
                sw = decode_swap(accts, data, account_keys)
                if sw is None:
                    continue
                ev = self.open.get(sw[0])
                if ev is None:
                    continue
                d = slot - ev["slot"]
                if 0 <= d <= FOLLOW_SLOTS:
                    payer = fee_payer if fee_payer is not None else (account_keys[0] if account_keys else None)
                    ev["follow"].append([d, self.slot_n[slot], sw[1], sw[2], sw[3], sw[4], payer,
                                         round(1000 * (now - ev["seen_ts"]), 1)] + tx_fees(account_keys, instructions))
        if self._watched and not top_pump and account_keys:
            hit = self._watched.intersection(account_keys)
            if hit:
                self._touch(hit, slot, now, instructions,
                            fee_payer if fee_payer is not None else account_keys[0])
        self._maybe_summary(now)

    def _reload_watched(self, now):
        self._w_chk = now
        try:
            mt = os.stat(WATCH_FILE).st_mtime
        except OSError:
            self._watched = frozenset()
            return
        if mt == self._w_mtime:
            return
        try:
            with open(WATCH_FILE) as f:
                self._watched = frozenset(x.strip() for x in f if x.strip())
            self._w_mtime = mt
        except OSError:
            pass

    def _touch(self, hit, slot, now, instructions, payer):
        """A tx without a top-level pump instruction lists a watched curve: a router CPI into pump (buy or sell)."""
        progs = []
        for program_id, _a, _d in instructions:
            if program_id not in progs:
                progs.append(program_id)
        for curve in hit:
            self.n["touches"] += 1
            self._send({"k": "touch", "curve": curve, "s": slot, "w": round(now, 4), "n": self.slot_n[slot],
                        "ms": round(1000 * (now - self.slot_first[slot]), 1), "p": payer, "progs": progs[:5]})

    def _send(self, d):
        try:
            self._fwd.sendto(json.dumps(d, separators=(",", ":")).encode(), ("127.0.0.1", SHRED_PORT))
        except OSError:
            self.n["fwd_errors"] += 1

    def _migration(self, m, slot, now, payer, fees=None):
        ev0 = self.open.get(m["pool"])
        if ev0 is not None:            # another migrate attempt on a pool we already follow (bots retry; most fail)
            self.n["migrate_repeats"] += 1
            ev0.setdefault("attempts", []).append([slot - ev0["slot"], self.slot_n[slot], payer,
                                                   round(1000 * (now - ev0["seen_ts"]), 1)])
            if self._fwd is not None and FWD_REPEATS:
                # 01-01 (Jerome's 8 bundle no-bags: grad_arm traded a FAILED early attempt and this window hid the
                # real migration a few slots later): every repeat attempt is forwarded too, marked r 1; grad_arm's
                # wait rule fires on the first one after the completing buy. One sendto, same as a curve buy.
                self.n["migrate_repeats_fwd"] += 1
                self._send({"k": "mig", "s": slot, "w": round(now, 4), "n": self.slot_n[slot],
                            "ms": round(1000 * (now - self.slot_first[slot]), 1), "pool": m["pool"],
                            "mint": m["mint"], "p": payer, "r": 1})
            return
        self.n["migrations"] += 1
        ev = dict(m, kind="migration", slot=slot, seen_ts=now, pos_in_slot=self.slot_n[slot], fees=fees,
                  ms_into_slot=round(1000 * (now - self.slot_first[slot]), 1), ms_left_in_slot=None,
                  payer=payer, follow=[], attempts=[[0, self.slot_n[slot], payer, 0.0]])
        self.open[m["pool"]] = ev
        if self._fwd is not None:
            self._send({"k": "mig", "s": slot, "w": round(now, 4), "n": ev["pos_in_slot"], "ms": ev["ms_into_slot"],
                        "pool": m["pool"], "mint": m["mint"], "p": payer})
        if self.on_migrate is not None:
            try:
                self.on_migrate(dict(ev))
            except Exception as e:     # noqa: BLE001
                self.q.put(("log", "[grad] on_migrate error %r" % (e,)))

    def _on_new_slot(self, slot, now):
        if slot <= self.top_slot:
            return
        self.top_slot = slot
        for pool, ev in list(self.open.items()):
            if ev["ms_left_in_slot"] is None and slot >= ev["slot"] + 1:
                ev["ms_left_in_slot"] = round(1000 * (now - ev["seen_ts"]), 1)
            if slot > ev["slot"] + FOLLOW_SLOTS:
                self.open.pop(pool, None)
                self.n["closed"] += 1
                self.q.put(("event", ev))
        if len(self.slot_first) > 200:
            for s in [s for s in self.slot_first if s < slot - 50]:
                self.slot_first.pop(s, None)
                self.slot_n.pop(s, None)

    def _maybe_summary(self, now):
        if now - self._last_summary < SUMMARY_S:
            return
        self._last_summary = now
        t = self._t_us
        self._t_us = []
        if t:
            ts = sorted(t)
            tim = "hook us/tx mean %.1f p99 %.1f max %.0f over %d txs" % (
                sum(t) / len(t), ts[min(len(ts) - 1, int(0.99 * len(ts)))], ts[-1], len(t))
        else:
            tim = "hook: no txs this minute"
        slow, self._slow = self._slow, []
        gcs, self._gc_ms = self._gc_ms, []
        gmax, self._gc_max = self._gc_max, (0.0, None)
        tim += " | slow>%dms %d (gc inside %d%s) | gc %d runs, max %.1f ms gen %s" % (
            self.SLOW_US // 1000, len(slow), sum(1 for x in slow if x[1]),
            (", worst " + "/".join(str(v) for v in max(slow))) if slow else "", len(gcs), gmax[0], gmax[1])
        cls = " ".join("%s %d" % (k[4:], v) for k, v in sorted(self.n.items()) if k.startswith("cls_") and v)
        self.q.put(("log", "[grad] migrations %d (repeats %d, unreadable %d, closed %d) verify ok %d bad %d unknown %d "
                    "[%s] | curve buys fwd %d (unreadable %d, send err %d, port %s) | CPI touches fwd %d (watching %d) | %s" % (
                        self.n["migrations"], self.n["migrate_repeats"], self.n["migrate_unreadable"],
                        self.n["closed"], self.n["verify_ok"], self.n["verify_bad"], self.n["verify_unknown"],
                        cls, self.n["curve_buys"], self.n["curve_buy_unreadable"], self.n["fwd_errors"],
                        SHRED_PORT or "off", self.n["touches"], len(self._watched), tim)))

    # -- background thread: writes + layout/seed check --------------------------------------------------------
    def run_background(self, stop=None):
        while stop is None or not stop.is_set():
            try:
                kind, item = self.q.get(timeout=0.2)
            except queue.Empty:
                kind = None
            if kind == "log":
                self.log(item)
            elif kind == "event":
                self.write(item)
                if self.fetch_tx is not None:
                    self._verify.append((item["seen_ts"] + VERIFY_DELAY_S, item))
            while self._verify and self.clock() >= self._verify[0][0]:
                _, ev = self._verify.pop(0)
                self.verify_one(ev)

    def verify_one(self, ev):
        rec = {"kind": "verify", "pool": ev["pool"], "slot": ev["slot"], "ts": self.clock(), "ok": None, "why": None,
               "payer": ev.get("payer"), "v": ev.get("v"), "attempts": len(ev.get("attempts") or [1])}
        try:
            try:
                tx = self.fetch_tx(ev["pool"], ev.get("slot"))
            except TypeError:          # an older one-argument fetch
                tx = self.fetch_tx(ev["pool"])
            rec.update(check_migration_tx(tx, ev))
        except Exception as e:         # noqa: BLE001
            rec["why"] = "fetch error %r" % (e,)
        self.n["verify_ok" if rec["ok"] else ("verify_bad" if rec["ok"] is False else "verify_unknown")] += 1
        if rec.get("cls"):
            self.n["cls_" + rec["cls"]] += 1
        self.write(rec)
        return rec


# verify classes (12-16, first box rows: 4 ok of 25; the shred stream carries FAILED txs too, and migration bots send
# migrate attempts before the curve completes, again after the pool exists, and on long-migrated mints):
#   ok             the pool's first tx is a pump.fun tx in our decoded slot, vaults hold the mints
#   late_repeat    the real migration landed earlier; what we saw was a later (failed) attempt
#   early_attempt  the pool's first tx comes after our slot: the attempt we saw failed, the real one came later
#   pool_older     the pool existed long before (>= 150 slots or > 5,000 sigs): a stray migrate on a live pool
#   no_pool        no tx at the pool address 20 s later: the attempt failed and nothing migrated (yet)
#   no_pump_found  first slot fetched but no pump.fun tx among its first 12 sigs
#   create_unseen  12-19: no tx that created the pool account among the first 12 tries (pump v3 curve buys list the
#                  pool address before it exists, so the oldest sig is no longer the migration; the migration is
#                  now the tx where the pool's lamports go 0 -> > 0, the observed slot is tried first)
# layout_ok = the decoded vaults hold the decoded mints in the REAL migration tx (decode check independent of timing).
def check_migration_tx(tx, ev):
    """The pool's migration tx (make_fetch_tx) vs the decoded event -> {ok, cls, why, d_slot, layout_ok, seed_sol,
    seed_tok, tx_slot, ...}."""
    if not tx:
        return {"ok": False, "cls": "no_pool", "why": "no transaction at the pool address"}
    out = {"tx_slot": tx.get("slot"), "first_slot": tx.get("_first_slot"), "capped": tx.get("_capped")}
    msg = (tx.get("transaction") or {}).get("message") or {}
    keys = [k if isinstance(k, str) else k.get("pubkey") for k in msg.get("accountKeys") or []]
    loaded = (tx.get("meta") or {}).get("loadedAddresses") or {}
    keys += list(loaded.get("writable") or []) + list(loaded.get("readonly") or [])
    bal = {}
    for b in (tx.get("meta") or {}).get("postTokenBalances") or []:
        i = b.get("accountIndex")
        if i is None or i >= len(keys):
            continue
        bal[keys[i]] = (b.get("mint"), int((b.get("uiTokenAmount") or {}).get("amount") or 0))
    has_pump = PUMP in keys
    bv, qv = bal.get(ev["base_vault"]), bal.get(ev["quote_vault"])
    layout = bool(bv and bv[0] == ev["mint"] and qv and qv[0] == ev["quote_mint"])
    out["layout_ok"] = layout if has_pump else None
    if bv is not None:
        out["seed_tok"] = bv[1]
    if qv is not None:
        out["seed_sol"] = qv[1]
    d = None if tx.get("slot") is None else ev["slot"] - tx["slot"]
    out["d_slot"] = d
    out["created"] = tx.get("_created")
    if tx.get("_created") is False and not tx.get("_capped"):
        cls = "create_unseen"          # 12-19: no tx that created the pool among the first tries (v3 buys list it)
    elif tx.get("_capped") or (d is not None and d >= 150):
        cls = "pool_older"
    elif not has_pump:
        cls = "no_pump_found"
    elif d == 0:
        cls = "ok" if layout else "layout_bad"
    elif d > 0:
        cls = "late_repeat"
    else:
        cls = "early_attempt"
    out["cls"] = cls
    out["ok"] = cls == "ok"
    out["why"] = None if cls == "ok" else "%s (d_slot %s, layout_ok %s)" % (cls, d, out["layout_ok"])
    out["sig"] = ((tx.get("transaction") or {}).get("signatures") or [None])[0]
    out["tried"], out["slot_sigs"] = tx.get("_tried"), tx.get("_slot_sigs")
    return out


def make_fetch_tx(rpc_url, timeout=10, max_tries=12):
    """pool -> getTransaction of its MIGRATION tx: the signatures in the pool's oldest slot (paging back up to
    5 x 1000), fetched one by one until one carries the pump program. getSignaturesForAddress doesn't order txs
    inside one slot, so the last signature in the list is often a slot-C sniper swap, not the migration (12-16:
    13 of 19 first verify rows bad). The returned tx carries '_tried' (txs fetched) and '_slot_sigs'."""
    def call(method, params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(rpc_url, data=body, headers={"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req, timeout=timeout)).get("result")

    def keys_of(tx):
        msg = (tx.get("transaction") or {}).get("message") or {}
        keys = [k if isinstance(k, str) else k.get("pubkey") for k in msg.get("accountKeys") or []]
        la = (tx.get("meta") or {}).get("loadedAddresses") or {}
        return keys + list(la.get("writable") or []) + list(la.get("readonly") or [])

    def created(tx, pool):
        """The tx that CREATED the pool account (lamports 0 -> > 0): the real migration. 12-19: pump v3 curve buys
        (BuyExactQuoteInV3) list the not-yet-created pool address, so the pool's oldest signature can be a curve
        buy minutes before the migration (DJkYXKvn: 0.3 SOL v3 buy 05:44, MigrateV2 05:55 -> was 'pool_older')."""
        keys, meta = keys_of(tx), tx.get("meta") or {}
        if pool not in keys:
            return False
        i = keys.index(pool)
        pre, post = meta.get("preBalances") or [], meta.get("postBalances") or []
        return i < len(pre) and i < len(post) and pre[i] == 0 and post[i] > 0

    def fetch(pool, slot=None):
        before, allsigs, every = None, [], []
        for _ in range(5):
            opts = {"limit": 1000, "commitment": "confirmed"}
            if before:
                opts["before"] = before
            sigs = call("getSignaturesForAddress", [pool, opts]) or []
            if not sigs:
                break
            allsigs = sigs
            every += sigs
            if len(sigs) < 1000:
                break
            before = sigs[-1]["signature"]
        if not allsigs:
            return None
        capped = len(allsigs) >= 1000
        first_slot = min(s.get("slot") or 0 for s in allsigs)
        meta = {"_first_slot": first_slot, "_capped": capped}
        ok = [s for s in reversed(every) if not s.get("err")]          # oldest first
        cands = [s["signature"] for s in ok if s.get("slot") == first_slot]
        order = ([s["signature"] for s in ok if slot is not None and s.get("slot") == slot] + cands
                 + [s["signature"] for s in ok])
        seen, first, fallback = set(), None, None
        for sig in order:
            if sig in seen:
                continue
            seen.add(sig)
            if len(seen) > max_tries:
                break
            tx = call("getTransaction", [sig, {"encoding": "json", "commitment": "confirmed",
                                               "maxSupportedTransactionVersion": 1}])
            if not tx:
                continue
            first = first or tx
            if created(tx, pool):
                tx.update(meta, _tried=len(seen), _slot_sigs=len(cands), _created=True)
                return tx
            if fallback is None and sig in cands and PUMP in keys_of(tx):
                fallback = tx
        out = fallback or first
        if out is not None:
            out.update(meta, _tried=len(seen), _slot_sigs=len(cands), _created=False)
        return out
    return fetch


# -- summary + would-be fills ---------------------------------------------------------------------------------
def replay(ev, seed_sol, seed_tok, entry, sol, fee_bps, exit_slot=3):
    """Constant-product replay of the followed queue with our buy inserted. entry: 'mig' (right behind the
    migration), 'half' (behind half of the other slot-C txs), 'c1' (front of C+1). Exit = sell everything after
    the last followed tx of slot C+exit_slot. A followed swap whose own limit fails on the replayed reserves is
    treated as failed (skipped). -> net fraction (before fixed costs), or None if the entry has no place."""
    f = [x for x in ev["follow"] if x[0] <= exit_slot]
    in_c = [i for i, x in enumerate(f) if x[0] == 0]
    if entry == "mig":
        at = 0
    elif entry == "half":
        at = (len(in_c) + 1) // 2      # behind half of the other slot-C txs (rounded up)
    elif entry == "c1":
        at = len(in_c)
    else:
        raise ValueError(entry)
    S, T = float(seed_sol), float(seed_tok)
    keep = 1 - fee_bps / 1e4
    mine = None

    def buy_quote(q):
        nonlocal S, T
        net = q * keep
        out = T * net / (S + net)
        S, T = S + net, T - out
        return out

    for i, x in enumerate(f + [None]):
        if i == at:
            mine = buy_quote(sol * 1e9)
        if x is None:
            break
        _, _, side, kind, a1, a2 = x[:6]
        if kind == "quote_in":
            net = a1 * keep
            out = T * net / (S + net)
            if a2 and out < a2:
                continue
            S, T = S + net, T - out
        elif kind == "base_out":
            if a1 >= T:
                continue
            need = S * a1 / (T - a1) / keep
            if a2 and need > a2:
                continue
            S, T = S + need * keep, T - a1
        else:                          # sell base_in
            out = S * a1 / (T + a1) * keep
            if a2 and out < a2:
                continue
            S, T = S - out, T + a1
    if mine is None:
        return None
    back = S * mine / (T + mine) * keep
    return back / (sol * 1e9) - 1


def summarize(path, sols=(0.5, 1.0, 2.0), fee_bps=0, cost=1.0, fixed_sol=0.0025):
    evs, ver = {}, {}
    with open(path) as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("kind") == "migration":
                evs[r["pool"]] = r
            elif r.get("kind") == "verify":
                ver[r["pool"]] = r

    def q(xs, p, nd=2):
        xs = sorted(x for x in xs if x is not None)
        return round(xs[min(len(xs) - 1, int(p * len(xs)))], nd) if xs else None

    out = []
    e = list(evs.values())
    if not e:
        print("no migrations yet")
        return ["no migrations yet"]
    span_h = max(1e-9, (max(x["seen_ts"] for x in e) - min(x["seen_ts"] for x in e)) / 3600)
    ok = [v for v in ver.values() if v.get("ok")]
    out.append("migrations %d over %.1f h (%.0f/day)   v1 %d v2 %d   verify ok %d, bad %d, unknown %d" % (
        len(e), span_h, 24 * len(e) / span_h if span_h > 0.5 else float("nan"),
        sum(1 for x in e if x["v"] == 1), sum(1 for x in e if x["v"] == 2), len(ok),
        sum(1 for v in ver.values() if v.get("ok") is False), sum(1 for v in ver.values() if v.get("ok") is None)))
    if any(v.get("cls") for v in ver.values()):
        out.append("verify classes: %s" % dict(Counter(v.get("cls") for v in ver.values()).most_common()))
        out.append("  layout_ok on the real migration tx (decode check): %s" % dict(Counter(
            v.get("layout_ok") for v in ver.values() if v.get("layout_ok") is not None)))
        byp = Counter((v.get("payer") or "?")[:8] for v in ver.values())
        for p, n in byp.most_common(6):
            cl = Counter(v.get("cls") for v in ver.values() if (v.get("payer") or "?")[:8] == p)
            out.append("  payer %s: %d seen, %s" % (p, n, dict(cl.most_common())))
    for v in [v for v in ver.values() if v.get("ok") is False][:3]:
        out.append("  bad: %s %s" % (v["pool"][:10], v["why"]))
    out.append("ms into slot C when we saw it: p10 %s median %s p90 %s   ms left in C: p10 %s median %s p90 %s" % (
        q([x["ms_into_slot"] for x in e], .1), q([x["ms_into_slot"] for x in e], .5),
        q([x["ms_into_slot"] for x in e], .9), q([x["ms_left_in_slot"] for x in e], .1),
        q([x["ms_left_in_slot"] for x in e], .5), q([x["ms_left_in_slot"] for x in e], .9)))
    seed_s = [v["seed_sol"] / 1e9 for v in ok if v.get("seed_sol")]
    seed_t = [v["seed_tok"] for v in ok if v.get("seed_tok")]
    out.append("seed SOL p10 %s median %s p90 %s   seed tokens (raw) median %s" % (
        q(seed_s, .1), q(seed_s, .5), q(seed_s, .9), q(seed_t, .5)))
    buys_c = [sum(1 for x in ev["follow"] if x[0] == 0 and x[2] == "buy") for ev in e]
    txs_c = [sum(1 for x in ev["follow"] if x[0] == 0) for ev in e]
    out.append("other swaps in slot C: median %s p90 %s (buys median %s)   pools with none in C: %d" % (
        q(txs_c, .5), q(txs_c, .9), q(buys_c, .5), sum(1 for n in txs_c if n == 0)))
    # what the slot-C competition pays: follow rows are [d, pos, side, kind, a1, a2, payer, ms, cu_price, cu_limit, tip]
    rows = [(i, x) for ev in e for i, x in enumerate([y for y in ev["follow"] if y[0] == 0]) if len(x) >= 11]
    if rows:
        def fee_line(label, xs):
            pr = [x[8] for _, x in xs]
            pay = [x[8] * (x[9] or 200000) / 1e15 for _, x in xs]          # SOL of priority fee
            tips = [x[10] / 1e9 for _, x in xs]
            out.append("  %-28s n %5d  CU price p50 %s p90 %s max %s micro-lamports | priority SOL p50 %s p90 %s | "
                       "tip SOL p50 %s p90 %s, %.0f%% tip" % (label, len(xs), q(pr, .5), q(pr, .9), q(pr, 1.0),
                                                             q(pay, .5, 6), q(pay, .9, 6), q(tips, .5, 6), q(tips, .9, 6),
                                                             100.0 * sum(1 for t in tips if t > 0) / len(xs)))
        out.append("fees paid by the other slot-C swaps (by place in the slot):")
        fee_line("1st outside tx", [r for r in rows if r[0] == 0])
        fee_line("2nd-3rd", [r for r in rows if 1 <= r[0] <= 2])
        fee_line("4th+", [r for r in rows if r[0] >= 3])
        fee_line("all slot-C buys", [r for r in rows if r[1][2] == "buy"])
    out.append("would-be fills (shred queue replay, fee %d bps per side, net of %.1f%% cost and %.4f SOL fixed; "
               "estimate only: failed txs we can't see are counted unless their own limit fails):" % (
                   fee_bps, cost, fixed_sol))
    for entry, label in (("mig", "behind migration"), ("half", "N+0.5 (half of slot C)"), ("c1", "front of C+1")):
        for sol in sols:
            nets = []
            for v in ok:
                ev = evs.get(v["pool"])
                if not ev or not v.get("seed_sol") or not v.get("seed_tok"):
                    continue
                r = replay(ev, v["seed_sol"], v["seed_tok"], entry, sol, fee_bps)
                if r is not None:
                    nets.append(100 * r - cost - 100 * fixed_sol / sol)
            if nets:
                out.append("  %-24s %4.1f SOL  n %4d  mean %+6.2f%%  median %+6.2f%%  win %3.0f%%  SOL/trade %+.4f" % (
                    label, sol, len(nets), statistics.mean(nets), statistics.median(nets),
                    100 * sum(1 for x in nets if x > 0) / len(nets), statistics.mean(nets) * sol / 100))
    print("\n".join(out))
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["summary"])
    ap.add_argument("file", nargs="?", default="grad-events.jsonl")
    ap.add_argument("--sol", default="0.5,1,2")
    ap.add_argument("--fee-bps", type=float, default=0, help="pool fee per side inside the replay (default 0: the 1%% --cost covers fees, as gradsnipe)")
    ap.add_argument("--cost", type=float, default=1.0, help="extra %% per round trip on top of the replay fee")
    ap.add_argument("--fixed-sol", type=float, default=0.0025)
    a = ap.parse_args()
    summarize(a.file, [float(s) for s in a.sol.split(",")], a.fee_bps, a.cost, a.fixed_sol)
