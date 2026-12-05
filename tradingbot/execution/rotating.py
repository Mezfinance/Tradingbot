"""Wallet rotation for the real-money launch canary (11-11).

The operators appear to pull once they recognise our wallet: a brand-new wallet's first trade
survives, then the next trades on that same wallet rug. Rotation spreads each trade across up to
``MAX_WALLETS`` wallets, preferring the least-recently-used (freshest) free wallet so every buy
enters on the wallet least likely to be recognised. With a single wallet set up — or when every
wallet is already busy — it reuses the least-recently-used wallet rather than skip the trade, so
rotation runs with one wallet as well as many. Built for the direct route only
(the LP route needs the same wallet to withdraw its own liquidity, which rotation would complicate,
and Jupiter routing is a separate experiment).

``RotatingExecutor`` wraps one direct executor per wallet and routes by token mint (the canary holds
one position per mint): a buy is assigned the least-recently-used free wallet; the sell goes back to
the wallet that holds the tokens; the assignment is persisted so a restart still sells from the right
wallet. A wallet frees on a successful sell, or is reclaimed after ``reclaim_s`` if its trade stuck
(a rugged pool whose sale never lands), so a wallet is never lost to rotation for good.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time

from tradingbot.execution.base import Fill

log = logging.getLogger(__name__)

MAX_WALLETS = 10
RECLAIM_S = 1200.0  # free a wallet whose trade has been open this long (a stuck/rugged position, written off at $0)
DRAINED_SOL = 1.0  # a fan-out leg that can't sell is burned+closed (rent back) only when the pool holds less SOL
STATE_FILE = "canary_rotation.json"  # next to the journal: mint -> wallet, so a restart sells from the right wallet


def read_canary_wallets(cfg) -> list:
    """Up to ``MAX_WALLETS`` rotation keys, from the configured file, the entrypoint's secret copy, or the
    ``TB_CANARY_WALLETS`` secret itself (a ``fly machine exec`` command sees only the last). The value is a JSON
    array whose elements are each a solana-keygen int array or a base58 string, or base58 keys one per line or
    comma-separated. Duplicate pubkeys are dropped and the first ``MAX_WALLETS`` are kept."""
    from tradingbot.execution.jupiter import load_keypair

    text = None
    for path in (getattr(cfg, "launch_canary_wallets_path", "") or "", "/run/secrets/canary_wallets.json"):
        if path and os.path.exists(path):
            with open(path) as fh:
                text = fh.read()
            break
    if text is None:
        text = os.environ.get("TB_CANARY_WALLETS")
    if not text or not text.strip():
        return []
    text = text.strip()
    keys = []
    if text.startswith("["):
        for el in json.loads(text):
            if isinstance(el, list):
                from solders.keypair import Keypair

                keys.append(Keypair.from_bytes(bytes(el)))
            else:
                keys.append(load_keypair(str(el)))
    else:
        for part in text.replace(",", "\n").split("\n"):
            if part.strip():
                keys.append(load_keypair(part))
    seen: set[str] = set()
    out = []
    for k in keys:
        pk = str(k.pubkey())
        if pk in seen:
            continue
        seen.add(pk)
        out.append(k)
        if len(out) >= MAX_WALLETS:
            break
    return out


def _insufficient(note: str) -> bool:
    """True when a sub refused because its wallet is out of SOL (the direct executor says 'wallet SOL low'), so the
    rotator should fall through to the next wallet rather than lose the probe/trade."""
    n = (note or "").lower()
    return "sol low" in n or "insufficient" in n


class RotatingExecutor:
    """Routes canary trades across sub-executors (one per wallet), one open trade per wallet."""

    def __init__(self, subs: list, state_path: str | None = None, reclaim_s: float = RECLAIM_S, clock=time.time,
                 fanout: int = 1):
        if not subs:
            raise ValueError("RotatingExecutor needs at least one wallet")
        self.subs = subs
        self.route = getattr(subs[0], "route", "direct")
        self.reclaim_s = reclaim_s
        self.clock = clock
        self.last_note = ""
        self._lock = threading.RLock()
        self._assign: dict[str, int] = {}   # mint -> sub index holding its open trade
        self._opened: dict[str, float] = {}  # mint -> when the trade was assigned
        self._used: dict[int, float] = {}    # sub index -> last time it opened a trade (missing = never used, freshest)
        self._pools: dict[str, str] = {}
        self.fanout = max(1, int(fanout or 1))  # > 1: each buy is split across this many wallets at once (12-05)
        self._multi: dict[str, list[int]] = {}  # mint -> every wallet holding part of a fan-out position
        self._state_path = state_path
        self._load()
        for mint, idx in self._assign.items():  # a reloaded trade must have its pool ready on its wallet to sell
            self._apply_pool(idx, mint)
        for mint, idxs in self._multi.items():
            for idx in idxs:
                self._apply_pool(idx, mint)

    # ---- persistence ----
    def _load(self) -> None:
        if not self._state_path or not os.path.exists(self._state_path):
            return
        try:
            with open(self._state_path) as fh:
                d = json.load(fh)
            n = len(self.subs)
            self._assign = {m: int(i) for m, i in d.get("assign", {}).items() if 0 <= int(i) < n}
            self._opened = {m: float(t) for m, t in d.get("opened", {}).items() if m in self._assign}
            self._used = {int(i): float(t) for i, t in d.get("used", {}).items() if 0 <= int(i) < n}
            self._pools = dict(d.get("pools", {}))
            self._multi = {m: [int(i) for i in v if 0 <= int(i) < n] for m, v in d.get("multi", {}).items()}
        except (OSError, ValueError):
            log.warning("could not read %s", self._state_path, exc_info=True)

    def _save(self) -> None:
        if not self._state_path:
            return
        try:
            tmp = self._state_path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump({"assign": self._assign, "opened": self._opened,
                           "used": {str(i): t for i, t in self._used.items()}, "multi": self._multi,
                           "pools": dict(list(self._pools.items())[-500:])}, fh)
            os.replace(tmp, self._state_path)
        except OSError:
            log.warning("could not save %s", self._state_path, exc_info=True)

    # ---- wallet selection ----
    def _busy(self) -> set[int]:
        return set(self._assign.values()) | {i for v in self._multi.values() for i in v}

    def _free_indices(self, need: int = 1) -> list[int]:
        n = len(self.subs)
        free = [i for i in range(n) if i not in self._busy()]
        if len(free) >= need:
            return free
        now = self.clock()  # too few free: reclaim wallets whose trade stuck past reclaim_s (a rug that never sold)
        for m, t in list(self._opened.items()):
            if now - t >= self.reclaim_s:
                self._assign.pop(m, None)
                self._multi.pop(m, None)
                self._opened.pop(m, None)
        return [i for i in range(n) if i not in self._busy()]

    def _candidates(self, token: str) -> tuple[int | None, list[int]]:
        """Wallets to try for a fresh action on `token`, freshest (lowest `_used`) first. A mint that already holds a
        stake/position keeps its wallet (no fallthrough); otherwise every free wallet is a candidate, so a drained one
        is skipped and the rotation moves to the next. When no wallet is free (one wallet set up, or all busy), the
        least-recently-used wallet is reused rather than the trade skipped. Returns (pre-assigned idx or None, list)."""
        pre = self._assign.get(token)
        if pre is not None:
            return pre, [pre]
        free = self._free_indices()
        if not free:  # none free: reuse the least-recently-used wallet (so a single wallet keeps trading)
            free = list(range(len(self.subs)))
        return None, sorted(free, key=lambda i: self._used.get(i, 0.0))

    def _holder(self, token: str) -> int:
        idx = self._assign.get(token)
        if idx is not None:
            return idx
        for i, sub in enumerate(self.subs):  # assignment lost (old restart): find the wallet that holds the tokens
            try:
                if sub.token_balance(token) > 0:
                    return i
            except Exception:  # noqa: BLE001
                continue
        return 0

    def _apply_pool(self, idx: int, token: str) -> None:
        pool = self._pools.get(token)
        if pool and hasattr(self.subs[idx], "remember_pool"):
            self.subs[idx].remember_pool(token, pool)

    # ---- executor surface ----
    def remember_pool(self, token: str, pool: str) -> None:
        with self._lock:
            self._pools[token] = pool
            idx = self._assign.get(token)
            self._save()
        if idx is not None:
            self._apply_pool(idx, token)

    def buy(self, token: str, usd: float, ref_price: float) -> Fill | None:
        if self.fanout > 1:
            return self._buy_fanout(token, usd, ref_price)
        with self._lock:
            pre, order = self._candidates(token)
            if not order:
                self.last_note = f"no free wallet (all {len(self.subs)} busy)"
                return None
        fill = None
        for pos, idx in enumerate(order):
            with self._lock:
                self._assign[token] = idx
                self._opened.setdefault(token, self.clock())
                self._save()
            self._apply_pool(idx, token)
            fill = self.subs[idx].buy(token, usd, ref_price)
            note = getattr(self.subs[idx], "last_note", "") or (getattr(fill, "note", "") if fill else "")
            with self._lock:
                if fill is None or not getattr(fill, "ok", True):  # never opened: release the wallet, keep it fresh
                    self._assign.pop(token, None)
                    self._opened.pop(token, None)
                    self._save()
                    self.last_note = note
                    if pre is None and pos < len(order) - 1 and _insufficient(note):
                        continue  # this wallet is out of SOL: try the next funded wallet
                    return fill
                self._used[idx] = self.clock()
                self.last_note = ""
                self._save()
                return fill
        return fill

    def feint(self, token: str, usd: float, commit: bool = True) -> str:
        """Probe the pool from the wallet that will hold the commit, so the feint and the real buy come from one
        wallet. Keeps the wallet assigned on 'alive' so buy() reuses it; releases it otherwise -- and always when
        `commit` is False (feint-only measurement runs make no commit, so the wallet must not stay assigned)."""
        with self._lock:
            pre, order = self._candidates(token)
            if not order:
                self.last_note = f"no free wallet (all {len(self.subs)} busy)"
                return "inconclusive"
        verdict = "inconclusive"
        for pos, idx in enumerate(order):
            with self._lock:
                self._assign[token] = idx
                self._opened.setdefault(token, self.clock())
                self._save()
            self._apply_pool(idx, token)
            sub = self.subs[idx]
            verdict = sub.feint(token, usd) if hasattr(sub, "feint") else "alive"
            self.last_feint = getattr(sub, "last_feint", {})
            self.last_note = getattr(sub, "last_note", "")
            with self._lock:
                self._used[idx] = self.clock()  # mark it used so the NEXT feint rotates to a fresher wallet: a feint-only
                # run must spread across the fresh wallets (operators track wallets), not pile onto one and drain it
                if pre is None and pos < len(order) - 1 and _insufficient(self.last_note):
                    self._assign.pop(token, None)  # this wallet is out of SOL: move to the next funded wallet
                    self._opened.pop(token, None)
                    self._save()
                    continue
                if verdict != "alive" or not commit:  # no commit coming (pulled, inconclusive, or feint-only): free it
                    self._assign.pop(token, None)
                    self._opened.pop(token, None)
                self._save()
                return verdict
        return verdict

    def probe_1slot(self, token: str, usd: float) -> dict:
        """Run the two-transaction 1-slot probe from the freshest free wallet (operators track wallets, so each probe
        rotates to a fresh one, like a feint). A clean probe holds nothing, so the wallet is freed afterwards and the
        real entry — a later buy() if the pool survives — picks its own fresh wallet. A 'trapped' probe (the sell did
        not recover) left the stake in this wallet, so it stays assigned for sell()/sweep to exit."""
        with self._lock:
            pre, order = self._candidates(token)
            if not order:
                self.last_note = f"no free wallet (all {len(self.subs)} busy)"
                return {"token": token, "usd": usd, "verdict": "skipped", "note": self.last_note}
        out = None
        for pos, idx in enumerate(order):
            with self._lock:
                self._assign[token] = idx
                self._opened.setdefault(token, self.clock())
                self._save()
            self._apply_pool(idx, token)
            sub = self.subs[idx]
            out = (sub.probe_1slot(token, usd) if hasattr(sub, "probe_1slot")
                   else {"token": token, "usd": usd, "verdict": "skipped", "note": "no direct route"})
            self.last_note = getattr(sub, "last_note", "")
            with self._lock:
                self._used[idx] = self.clock()  # rotate the next probe to a fresher wallet
                out["wallet"] = idx
                if pre is None and pos < len(order) - 1 and _insufficient(self.last_note):
                    self._assign.pop(token, None)  # this wallet is out of SOL: move to the next funded wallet
                    self._opened.pop(token, None)
                    self._save()
                    continue
                if out.get("verdict") != "trapped":  # a clean probe holds nothing: free the wallet
                    self._assign.pop(token, None)
                    self._opened.pop(token, None)
                self._save()
                return out
        return out

    def round_trip(self, token: str, usd: float):
        """Delegate the direct-route honeypot/sell-route simulation to a wallet (read-only, nothing sent): the one
        assigned to this mint if any, else the first. The pool is applied so the sub can read it."""
        with self._lock:
            idx = self._assign.get(token, 0)
            self._apply_pool(idx, token)
        sub = self.subs[idx]
        if self.fanout > 1:  # each wallet only ever buys its part, so simulate the part (the full size can exceed one
            usd = usd / self.fanout  # wallet's SOL, which the sim reports as unreadable and the gate skips the pick)
        return sub.round_trip(token, usd) if hasattr(sub, "round_trip") else None

    def pool_sol(self, token: str) -> float | None:
        """Read the pool's current SOL reserve through a wallet (read-only), for the probe survival watch."""
        with self._lock:
            idx = self._assign.get(token, 0)
            self._apply_pool(idx, token)
        sub = self.subs[idx]
        return sub.pool_sol(token) if hasattr(sub, "pool_sol") else None

    def pool_price(self, token: str) -> float | None:
        """Read the pool's current price through a wallet (read-only), for the canary's two-stage climb check."""
        with self._lock:
            idx = self._holder(token)
            self._apply_pool(idx, token)
        sub = self.subs[idx]
        return sub.pool_price(token) if hasattr(sub, "pool_price") else None

    # ---- fan-out (12-05): one position held across several wallets ----
    def _buy_fanout(self, token: str, usd: float, ref_price: float) -> Fill | None:
        """Split the buy into `fanout` equal buys, one per wallet, sent at the same time (freshest free wallets first).
        Needs that many free wallets, else the trade is skipped. The landed parts make one position."""
        from concurrent.futures import ThreadPoolExecutor

        with self._lock:
            if token in self._multi or token in self._assign:
                self.last_note = "already holding this token"
                return None
            free = sorted(self._free_indices(self.fanout), key=lambda i: self._used.get(i, 0.0))
            if len(free) < self.fanout:
                self.last_note = f"fan-out needs {self.fanout} free wallets, {len(free)} free"
                return None
            idxs = free[:self.fanout]
            self._multi[token] = list(idxs)
            self._assign[token] = idxs[0]  # pool reads go through the first wallet
            self._opened[token] = self.clock()
            self._save()
        for idx in idxs:
            self._apply_pool(idx, token)
        part = usd / self.fanout
        with ThreadPoolExecutor(max_workers=len(idxs)) as pool:
            fills = list(pool.map(lambda i: (i, self._safe(self.subs[i].buy, token, part, ref_price)), idxs))
        ok = [(i, f) for i, f in fills if f is not None and getattr(f, "ok", False)]
        with self._lock:
            now = self.clock()
            for i, _ in fills:
                self._used[i] = now
            if not ok:
                self._multi.pop(token, None)
                self._assign.pop(token, None)
                self._opened.pop(token, None)
                self._save()
                bad = [f for _, f in fills if f is not None]
                self.last_note = f"0/{len(idxs)} wallets bought" + (f" ({bad[0].note})" if bad else "")
                return bad[0] if bad else None
            self._multi[token] = [i for i, _ in ok]
            self._assign[token] = ok[0][0]
            self._save()
        qty = sum(f.qty for _, f in ok)
        fee = sum(f.fee_usd for _, f in fills if f is not None)  # failed parts still cost their network fee
        spent = sum(f.usd for _, f in ok) + sum(f.usd for _, f in fills if f is not None and not f.ok)
        self.last_note = f"{len(ok)}/{len(idxs)} wallets"
        return Fill(qty=qty, price=(spent - fee) / qty if qty else 0.0, usd=spent, fee_usd=fee,
                    tx=",".join(f.tx for _, f in ok if f.tx), note=self.last_note)

    @staticmethod
    def _safe(fn, *args):
        try:
            return fn(*args)
        except Exception:  # noqa: BLE001 (one wallet's failure must not lose the others' fills)
            log.warning("fan-out leg failed", exc_info=True)
            return None

    def _sell_one(self, idx: int, token: str) -> tuple[Fill | None, float, bool]:
        """Sell this wallet's whole balance (a full sale closes the token account: rent back), with one retry. If it
        still can't sell and the pool is drained (SOL reserve under DRAINED_SOL: a pull), burn the leftover and close
        the account so the rent comes back. A live pool's unsold balance is left for the sweep, never burned."""
        from tradingbot.execution.pumpswap_direct import SWEEP_QTY

        sub = self.subs[idx]
        self._apply_pool(idx, token)
        fill = self._safe(sub.sell, token, SWEEP_QTY, 0.0)
        back = 0.0
        if fill is None or not getattr(fill, "ok", False):
            if fill is not None:
                back -= fill.fee_usd  # the first, failed try still paid its network fee
            fill = self._safe(sub.sell, token, SWEEP_QTY, 0.0) or fill
        burned = False
        if (fill is None or not getattr(fill, "ok", False)) and hasattr(sub, "burn_close"):
            sol = self._safe(sub.pool_sol, token) if hasattr(sub, "pool_sol") else None
            if sol is not None and sol < DRAINED_SOL:
                back += self._safe(sub.burn_close, token) or 0.0
                burned = True
        return fill, back, burned

    def _sell_fanout(self, token: str, qty: float) -> Fill:
        """Sell every wallet of a fan-out position at once. The position always closes: proceeds of the legs that
        sold plus rent back from burned accounts; legs that could not sell count as zero."""
        from concurrent.futures import ThreadPoolExecutor

        idxs = list(self._multi.get(token) or [])
        with ThreadPoolExecutor(max_workers=max(1, len(idxs))) as pool:
            res = list(pool.map(lambda i: self._sell_one(i, token), idxs))
        ok = [f for f, _, _ in res if f is not None and getattr(f, "ok", False)]
        rent_back = sum(b for _, b, _ in res)  # USD of rent back from burned-and-closed accounts (net of their fee)
        with self._lock:  # every wallet is done with this token: free them all
            self._multi.pop(token, None)
            self._assign.pop(token, None)
            self._opened.pop(token, None)
            self._save()
        fee = sum(f.fee_usd for f, _, _ in res if f is not None) - rent_back
        usd = sum(f.usd for f in ok) - sum(f.usd for f, _, _ in res if f is not None and not f.ok) + rent_back
        burned = sum(1 for _, _, bu in res if bu)
        self.last_note = f"{len(ok)}/{len(idxs)} wallets sold" + (f", {burned} burned+closed" if burned else "")
        q = qty if qty and qty < 1e17 else sum(f.qty for f in ok)
        return Fill(qty=q, price=usd / q if q else 0.0, usd=usd, fee_usd=fee,
                    tx=",".join(f.tx for f in ok if f.tx), note=self.last_note)

    def sell(self, token: str, qty: float, ref_price: float) -> Fill | None:
        if token in self._multi:
            return self._sell_fanout(token, qty)
        idx = self._holder(token)
        self._apply_pool(idx, token)
        fill = self.subs[idx].sell(token, qty, ref_price)
        with self._lock:
            if fill is not None and getattr(fill, "ok", False):  # a successful (full) exit frees the wallet
                self._assign.pop(token, None)
                self._opened.pop(token, None)
                self._save()
        return fill

    def sweep(self, keep=frozenset(), apply: bool = True) -> dict:
        merged: dict = {"closed": 0, "usd_back": 0.0, "held": []}
        for sub in self.subs:
            if not hasattr(sub, "sweep"):
                continue
            try:
                r = sub.sweep(keep, apply)
            except TypeError:
                try:
                    r = sub.sweep(keep)
                except Exception:  # noqa: BLE001
                    continue
            except Exception:  # noqa: BLE001
                continue
            for k, v in r.items():
                if isinstance(v, bool):
                    merged[k] = v
                elif isinstance(v, (int, float)):
                    merged[k] = merged.get(k, 0) + v
                elif isinstance(v, list):
                    merged[k] = merged.get(k, []) + v
                else:
                    merged[k] = v
        return merged

    def token_balance(self, mint: str) -> int:
        if mint in self._multi:
            return sum(self.subs[i].token_balance(mint) for i in self._multi[mint])
        return self.subs[self._holder(mint)].token_balance(mint)


FRESH_KEYS_FILE = "canary_fresh_batch.json"  # next to the journal (0600): the current batch's keys, for a restart
ACTIVE_FRESH = None  # the running engine's FreshFanoutExecutor (one per process), read by the dashboard panel


def _load_batch_file(path: str):
    """(treasury, [wallet keypairs], funded) from a batch file, or (None, [], False)."""
    if not path or not os.path.exists(path):
        return None, [], False
    with open(path) as fh:
        d = json.load(fh)
    from solders.keypair import Keypair
    t = Keypair.from_bytes(bytes(d["treasury"])) if d.get("treasury") else None
    return t, [Keypair.from_bytes(bytes(k)) for k in d.get("keys", [])], bool(d.get("funded"))


def sweep_batch(prov, treasury, keys: list, dest) -> int:
    """Sweep every wallet of a batch and then its treasury to `dest` (the canary wallet). Returns lamports sent."""
    from concurrent.futures import ThreadPoolExecutor

    def one(k):
        try:
            return int(prov.sweep(k, dest, "fresh wallet -> canary wallet") or 0)
        except Exception:  # noqa: BLE001
            log.warning("recover sweep failed", exc_info=True)
            return 0
    total = 0
    if keys:
        with ThreadPoolExecutor(max_workers=len(keys)) as pool:
            total += sum(pool.map(one, keys))
    if treasury is not None:
        total += one(treasury)
    return total


def recover_batch_file(path: str, prov, reserve) -> dict:
    """Sweep a saved batch (wallets + treasury) back to the canary wallet when no engine executor is running (the
    canary was switched to another mode and restarted). Marks the batch unfunded so a later run re-funds it."""
    t, keys, _ = _load_batch_file(path)
    if t is None and not keys:
        return {"ok": False, "msg": "No fresh-wallet batch on this machine."}
    sent = sweep_batch(prov, t, keys, reserve.pubkey())
    with open(path) as fh:
        d = json.load(fh)
    d["funded"] = False
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(d, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return {"ok": True, "sol": round(sent / 1e9, 6),
            "msg": f"Swept {sent / 1e9:.4f} SOL from {len(keys)} wallets + treasury back to the canary wallet."}


class FreshFanoutExecutor(RotatingExecutor):
    """A brand-new batch of wallets for every trade (12-05, Jerome), on the `provision` flow: every trade gets a
    brand-new treasury and `n` brand-new wallets; the treasury funds the wallets, the trade fans out across them
    ($usd/n each, all sold together at the exit), then the used wallets AND the old treasury are swept into the next
    brand-new treasury, which funds the next batch. The reserve (the canary wallet) only tops a treasury up when it
    is short. Keys go to `keyvault` before any SOL moves. Transfers reuse `provision.Provisioner`. The next batch is
    prepared in the background after each sell. A batch whose buy never landed stays funded and is reused."""

    def __init__(self, make_sub, reserve, prov, n: int = 10, fund_lamports: int = 40_000_000, jitter: float = 0.2,
                 keys_path: str | None = None, state_path: str | None = None, clock=time.time, rng=None,
                 new_keypair=None, vault=None):
        import random

        self.make_sub, self.reserve, self.prov = make_sub, reserve, prov
        self.n, self.fund_lamports, self.jitter = max(1, int(n)), int(fund_lamports), jitter
        self.keys_path = keys_path
        self.rng = rng or random.Random()
        self._new_keypair = new_keypair
        self._vault_fn = vault
        self._prep_lock = threading.Lock()
        self.treasury = None
        self.keys: list = []
        self._funded = False
        self.batches = 0  # batches rolled over since start
        self.recovering = False
        from collections import deque
        self.events: deque = deque(maxlen=40)  # (ts, kind, msg) for the dashboard panel; addresses + amounts only
        self._load_batch()
        if self.treasury is None:
            self.treasury = self._gen()
            self._record(self.treasury, "canary fresh treasury")
        if not self.keys:
            self._make_batch()
        super().__init__([make_sub(k) for k in self.keys], state_path=state_path, clock=clock, fanout=self.n)
        for s in self.subs:
            s._pool_file = None
        self._ev("start", f"batch of {len(self.keys)} wallets loaded ({'funded' if self._funded else 'not funded'})")

    def _ev(self, kind: str, msg: str) -> None:
        self.events.append({"ts": time.time(), "kind": kind, "msg": msg})

    # ---- keys ----
    def _gen(self):
        if self._new_keypair:
            return self._new_keypair()
        from solders.keypair import Keypair
        return Keypair()

    def _record(self, kp, label: str = "canary fresh wallet") -> None:
        try:
            if self._vault_fn:
                self._vault_fn(kp)
            else:
                from tradingbot import keyvault
                keyvault.record(label, kp, "per-trade fan-out (12-05)")
        except Exception:  # noqa: BLE001
            log.warning("keyvault record failed", exc_info=True)

    def _save_batch(self) -> None:
        if not self.keys_path:
            return
        tmp = self.keys_path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"treasury": list(bytes(self.treasury)), "keys": [list(bytes(k)) for k in self.keys],
                       "funded": self._funded}, fh)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.keys_path)

    def _load_batch(self) -> None:
        if not self.keys_path or not os.path.exists(self.keys_path):
            return
        try:
            with open(self.keys_path) as fh:
                d = json.load(fh)
            from solders.keypair import Keypair
            if d.get("treasury"):
                self.treasury = Keypair.from_bytes(bytes(d["treasury"]))
            self.keys = [Keypair.from_bytes(bytes(k)) for k in d.get("keys", [])]
            self._funded = bool(d.get("funded"))
        except Exception:  # noqa: BLE001
            log.warning("could not read %s", self.keys_path, exc_info=True)

    def _make_batch(self) -> None:
        self.keys = [self._gen() for _ in range(self.n)]
        for k in self.keys:  # keys are safe in the vault before a lamport moves
            self._record(k)
        self._funded = False
        self._save_batch()

    # ---- money movement ----
    def _need(self) -> int:
        return int(self.n * self.fund_lamports * (1 + self.jitter)) + 2 * self.n * 5_000 + 1_000_000

    def _top_up(self) -> None:
        """Top the treasury up from the reserve (canary wallet) when it can't fund a whole batch."""
        bal = self.prov.balance(self.treasury.pubkey())
        if bal < self._need():
            self.prov.send(self.reserve, self.treasury.pubkey(), self._need() - bal, "top up fresh treasury")

    def _fund(self) -> int:
        """Fund every wallet of the batch from the treasury at once (jittered so balances aren't uniform)."""
        from concurrent.futures import ThreadPoolExecutor

        self._top_up()

        def one(k):
            amt = int(self.fund_lamports * (1 + self.rng.uniform(-self.jitter, self.jitter)))
            return self.prov.send(self.treasury, k.pubkey(), amt, "fund fresh wallet")

        with ThreadPoolExecutor(max_workers=len(self.keys)) as pool:
            ok = sum(1 for r in pool.map(one, self.keys) if r)
        self._funded = ok > 0
        self._save_batch()
        self._ev("fund", f"funded {ok}/{len(self.keys)} wallets from the treasury")
        return ok

    def _next_batch(self) -> None:
        """New treasury + new wallets; sweep the used wallets and the old treasury into the new treasury; fund."""
        from concurrent.futures import ThreadPoolExecutor

        with self._prep_lock:
            old_keys, old_t = list(self.keys), self.treasury
            new_t = self._gen()
            self._record(new_t, "canary fresh treasury")
            self.treasury = new_t
            self._make_batch()  # persists the new treasury + keys before anything moves
            dest = new_t.pubkey()
            with ThreadPoolExecutor(max_workers=max(1, len(old_keys))) as pool:
                list(pool.map(lambda k: self._safe(self.prov.sweep, k, dest, "fresh wallet"), old_keys))
            self._safe(self.prov.sweep, old_t, dest, "old treasury")
            subs = [self.make_sub(k) for k in self.keys]
            for s in subs:
                s._pool_file = None
            with self._lock:
                self.subs = subs
                self._used = {}
            self.batches += 1
            self._ev("rollover", f"new treasury {str(dest)[:6]}: swept {len(old_keys)} used wallets + old treasury in")
            self._fund()

    # ---- executor surface ----
    def _ensure_funded(self) -> bool:
        with self._prep_lock:  # wait for a background batch prep to finish
            if not self._funded:
                if self._fund() == 0:
                    self.last_note = "fresh batch: funding failed"
                    self._ev("error", "funding failed: no buy")
                    return False
        return True

    def round_trip(self, token: str, usd: float):
        """The engine's direct-route gate simulates a buy on a batch wallet BEFORE buy() runs, and a brand-new batch
        holds 0 SOL, so the sim always failed and every pick was skipped as 'no direct route (pool unreadable)'
        (12-05 05:32, DykQTWGw). Fund the batch first; a batch whose pick the gate rejects stays funded and is reused."""
        if not self._ensure_funded():
            return None
        return super().round_trip(token, usd)

    def buy(self, token: str, usd: float, ref_price: float) -> Fill | None:
        with self._prep_lock:  # wait for a background batch prep to finish
            if not self._funded:
                if self._fund() == 0:
                    self.last_note = "fresh batch: funding failed"
                    self._ev("error", "funding failed: no buy")
                    return None
        fill = self._buy_fanout(token, usd, ref_price)
        self._ev("buy", f"{token[:6]} ${usd:.2f}: {self.last_note or ('ok' if fill and fill.ok else 'failed')}")
        return fill

    def sell(self, token: str, qty: float, ref_price: float) -> Fill | None:
        if token not in self._multi:
            return super().sell(token, qty, ref_price)
        fill = self._sell_fanout(token, qty)
        self._ev("sell", f"{token[:6]} ${fill.usd:.2f} back: {self.last_note}")
        threading.Thread(target=self._safe, args=(self._next_batch,), daemon=True, name="fresh-batch").start()
        return fill

    # ---- dashboard surface ----
    def status(self) -> dict:
        """Addresses and state only (never keys)."""
        with self._lock:
            open_ = list(self._multi)
        return {"n": self.n, "fund_sol": self.fund_lamports / 1e9, "need_sol": round(self._need() / 1e9, 4),
                "treasury": str(self.treasury.pubkey()), "wallets": [str(k.pubkey()) for k in self.keys],
                "reserve": str(self.reserve.pubkey()), "funded": self._funded,
                "preparing": self._prep_lock.locked() and not self.recovering, "recovering": self.recovering,
                "open": open_, "batches": self.batches, "last_note": self.last_note, "events": list(self.events)}

    def recover(self) -> dict:
        """Sweep the current batch (wallets + treasury) back to the canary wallet, e.g. at the end of a run. Refused
        while a fan-out position is open; waits for a batch prep to finish. The batch stays (unfunded): the next buy
        re-funds it from the canary wallet."""
        with self._lock:
            if self._multi:
                return {"ok": False, "msg": f"{len(self._multi)} position(s) still open; recover after they sell."}
        if not self._prep_lock.acquire(timeout=120):
            return {"ok": False, "msg": "A batch is being prepared; try again in a minute."}
        self.recovering = True
        try:
            sent = sweep_batch(self.prov, self.treasury, list(self.keys), self.reserve.pubkey())
            self._funded = False
            self._save_batch()
            self._ev("recover", f"swept {sent / 1e9:.4f} SOL back to the canary wallet")
            return {"ok": True, "sol": round(sent / 1e9, 6),
                    "msg": f"Swept {sent / 1e9:.4f} SOL from {len(self.keys)} wallets + treasury to the canary wallet."}
        finally:
            self.recovering = False
            self._prep_lock.release()
