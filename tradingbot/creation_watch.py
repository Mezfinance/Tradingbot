"""Pool-creation watch for the same-slot landing test (12-06, Jerome: land in a hand-made pumpswap pool's creation
slot, behind the creator's own buys, and sell 2 slots later). MEASURE ONLY: nothing here sends a transaction.

Taps the shred consumer's `on_tx(slot, account_keys, instructions, fee_payer)` stream (the same top-level view the
box decodes swaps from) and, for every pumpswap `create_pool` instruction, records:
  * slot C, wall time we saw it, how far into slot C that was (ms since the first tx of slot C reached us) and,
    once slot C+1 starts streaming, how much of slot C was left (ms until the first tx of C+1) -- the latency
    budget a same-slot buy has;
  * pool, base/quote mint, hand-made or not, creator (fee payer) and the deposit amounts from the instruction data;
  * whether the creation tx itself also carries a pumpswap buy (in-tx bundle), then every later pumpswap swap on
    that pool in slot C, C+1, C+2 in stream order: creator vs other wallet, buy vs sell (the queue we would sit in);
  * a layout check: VERIFY_DELAY_S after the creation a confirmed getAccountInfo of the pool (fetch callable, the
    research key) must parse as a pumpswap pool whose base/quote/LP mints, both vaults and creator equal the ones
    decoded from the instruction accounts. Until that check passes on live data the account layout below is an assumption, not a fact.
It also counts pumpswap instructions by discriminator that are neither a decoded swap nor create_pool, printed
in the summary line, so a wrong create_pool discriminator shows up as a busy unknown one.

create_pool (pump_amm IDL, Anchor sha256("global:create_pool")[:8]): accounts 0 pool, 1 global_config, 2 creator,
3 base_mint, 4 quote_mint, 5 lp_mint, 9 pool_base_token_account, 10 pool_quote_token_account; data after the
discriminator: index u16, base_amount_in u64, quote_amount_in u64 (then coin_creator, ignored here).

Box: copied flat into /root/ls/prev2/ beside localshred_consumer.py; the runner patch `creation_patch.sh` adds
`--creation 1` (wraps Consumer.on_tx, writes --creation-out JSONL, one summary line a minute).
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import Counter, deque

try:                                       # in-package and box-flat both work
    from . import localshred_consumer as lc
    from .data import pumpswap as ps
except ImportError:                        # noqa: E722
    try:
        import localshred_consumer as lc
    except ImportError:                    # box: frontrun_live etc. live one level up (/root/ls) from prev2/
        import os as _os
        import sys as _sys
        _sys.path.append(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
        import localshred_consumer as lc
    try:
        import pumpswap as ps
    except ImportError:
        ps = None

PROGRAM = lc.PROGRAM
WSOL = lc.WSOL
CREATE_POOL = hashlib.sha256(b"global:create_pool").digest()[:8]
I_POOL, I_CREATOR, I_BASE, I_QUOTE, I_LP, I_BVAULT, I_QVAULT = 0, 2, 3, 4, 5, 9, 10
FOLLOW_SLOTS = 2                           # follow swaps on a new pool through C+2
VERIFY_DELAY_S = 5.0
SUMMARY_S = 60.0
# Swap discriminators decoded here directly (v1 + v2, same account layout: 0 pool, 3 base mint, 4 quote mint), so
# the queue doesn't depend on the box's localshred_consumer version: the 12-06 box copy predates v2 decode and
# its first live run listed sell_v2 / buy_v2 / buy_exact_quote_in_v2 as unknown.
_V2 = {"sell": bytes.fromhex("5df6823ce7e940b2"), "buy": bytes.fromhex("b817ee6167c5d33d"),
       "buy_q": bytes.fromhex("c2ab1c46684d5b2f")}
SELL_ALL = frozenset(getattr(lc, "SELL_DISCS", frozenset())) | {_V2["sell"]}
BUY_ALL = (frozenset(getattr(lc, "DIRECT_BUY_DISCS", getattr(lc, "BUY_DISCS", frozenset())))
           | {_V2["buy"], _V2["buy_q"]})
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
VERIFY_KEYS = ("base_mint", "quote_mint", "lp_mint", "base_vault", "quote_vault", "creator_acct", "coin_creator")


def lc_b58(b):
    """base58 of raw bytes (Solana alphabet), stdlib only."""
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    n = int.from_bytes(bytes(b), "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = alphabet[r] + out
    pad = len(bytes(b)) - len(bytes(b).lstrip(b"\0"))
    return "1" * pad + out


def decode_create(program_id, accts, data, account_keys):
    """One top-level instruction -> creation dict, or None if it is not a pumpswap create_pool we can read."""
    if program_id != PROGRAM or len(data) < 8 + 2 + 8 + 8 or bytes(data[:8]) != CREATE_POOL:
        return None
    if len(accts) <= I_QVAULT:
        return None
    try:
        k = [account_keys[a] for a in accts]
    except IndexError:
        return None
    base, quote = k[I_BASE], k[I_QUOTE]
    token = quote if base == WSOL else base
    raw = bytes(data)
    base_in = int.from_bytes(raw[10:18], "little")
    quote_in = int.from_bytes(raw[18:26], "little")
    coin_creator = lc_b58(raw[26:58]) if len(raw) >= 58 else None
    return {"pool": k[I_POOL], "creator_acct": k[I_CREATOR], "base_mint": base, "quote_mint": quote,
            "lp_mint": k[I_LP], "base_vault": k[I_BVAULT], "quote_vault": k[I_QVAULT], "token_mint": token,
            "sol_pair": WSOL in (base, quote), "handmade": lc.is_handmade(token),
            "index": int.from_bytes(raw[8:10], "little"), "base_in": base_in, "quote_in": quote_in,
            "sol_in": quote_in if quote == WSOL else (base_in if base == WSOL else None),
            "coin_creator": coin_creator}


def decode_swap(program_id, accts, data, account_keys, payer):
    """-> (pool, is_token_buy, payer) for a top-level pumpswap swap (v1 or v2) on a SOL pair; None if not a swap;
    'unreadable' if it is a swap whose accounts we can't resolve (e.g. behind an unresolved lookup table)."""
    disc = bytes(data[:8]) if data is not None and len(data) >= 8 else None
    if program_id != PROGRAM or disc is None:
        return None
    if disc in SELL_ALL:
        inst_buy = False
    elif disc in BUY_ALL:
        inst_buy = True
    else:
        return None
    try:
        pool, base, quote = account_keys[accts[0]], account_keys[accts[3]], account_keys[accts[4]]
    except (IndexError, TypeError, KeyError):
        return "unreadable"
    if (base == WSOL) == (quote == WSOL):
        return "unreadable"
    token_is_base = base != WSOL
    return pool, inst_buy == token_is_base, payer


class CreationWatch:
    """Feed it every transaction the consumer sees (`on_tx`); it never touches the consumer's own state."""

    def __init__(self, write, fetch=None, clock=time.time, log=print, handmade_only=True, on_create=None):
        self.write, self.fetch, self.clock, self.log = write, fetch, clock, log
        self.on_create = on_create         # live probe hook: called with the event right after the create shred
        self.on_mint = None                # live probe hook: (mint, decimals, token program) from InitializeMint(2)
        self.handmade_only = handmade_only
        self.slot_first = {}               # slot -> wall time its first tx reached us
        self.slot_n = Counter()            # slot -> txs seen so far (stream position)
        self.open = {}                     # pool -> event dict, until C+FOLLOW_SLOTS has passed
        self.unknown = Counter()           # pumpswap discriminators that are neither swaps nor create_pool
        self.n = Counter()
        self._verify_q = deque()
        self._expected = {}                # pool -> decoded accounts, for the layout check
        self._lock = threading.Lock()
        self._last_summary = clock()
        self.top_slot = -1

    # -- stream ---------------------------------------------------------------------------------------------
    def on_tx(self, slot, account_keys, instructions, fee_payer=None):
        try:
            self._on_tx(slot, account_keys, instructions, fee_payer)
        except Exception as e:             # never break the consumer's thread
            self.n["errors"] += 1
            if self.n["errors"] <= 5:
                self.log("[creation] error %r" % (e,))

    def _on_tx(self, slot, account_keys, instructions, fee_payer):
        now = self.clock()
        if slot not in self.slot_first:
            self.slot_first[slot] = now
            self._on_new_slot(slot, now)
        self.slot_n[slot] += 1
        pos = self.slot_n[slot]
        payer = fee_payer if fee_payer is not None else (account_keys[0] if account_keys else None)
        creates, swaps = [], []
        for program_id, accts, data in instructions:
            if program_id != PROGRAM:
                if (self.on_mint is not None and program_id in TOKEN_PROGRAMS and data is not None
                        and len(data) >= 2 and data[0] in (0, 20) and accts):
                    try:                   # InitializeMint (0) / InitializeMint2 (20): data[1] = decimals, acct 0 = mint
                        self.on_mint(account_keys[accts[0]], data[1], program_id)
                    except Exception:      # noqa: BLE001
                        pass
                continue
            c = decode_create(program_id, accts, data, account_keys)
            if c is not None:
                creates.append(c)
                continue
            sw = decode_swap(program_id, accts, data, account_keys, payer)
            if sw == "unreadable":
                self.n["swap_unreadable"] += 1
            elif sw is not None:
                swaps.append(sw)
            elif data is not None and len(data) >= 8:
                self.unknown[bytes(data[:8]).hex()] += 1
        for c in creates:
            self.n["creates"] += 1
            if not c["sol_pair"] or (self.handmade_only and not c["handmade"]):
                self.n["skipped_not_handmade_sol"] += 1
                continue
            ev = dict(c, kind="create", slot=slot, seen_ts=now, pos_in_slot=pos,
                      ms_into_slot=round(1000 * (now - self.slot_first[slot]), 1), payer=payer,
                      ms_left_in_slot=None, intx_buys=0, follow=[])
            self.open[c["pool"]] = ev
            self.n["handmade_creates"] += 1
            if self.on_create is not None:
                try:
                    self.on_create(dict(ev))
                except Exception as e:     # the probe must never break the stream
                    self.log("[creation] on_create error %r" % (e,))
            if self.fetch is not None:
                self._expected[c["pool"]] = {k: c[k] for k in VERIFY_KEYS}
                self._verify_q.append((now + VERIFY_DELAY_S, c["pool"]))
        for sw_pool, sw_buy, sw_payer in swaps:
            ev = self.open.get(sw_pool)
            if ev is None:
                continue
            if creates and any(c["pool"] == sw_pool for c in creates):
                if sw_buy:
                    ev["intx_buys"] += 1   # a buy in the creation tx itself
                continue
            d = slot - ev["slot"]
            if 0 <= d <= FOLLOW_SLOTS:
                ev["follow"].append([d, pos, "creator" if sw_payer == ev["payer"] else "other",
                                     "buy" if sw_buy else "sell", round(1000 * (now - ev["seen_ts"]), 1)])
        self._maybe_summary(now)

    def _on_new_slot(self, slot, now):
        if slot <= self.top_slot:
            return
        self.top_slot = slot
        for pool, ev in list(self.open.items()):
            if ev["ms_left_in_slot"] is None and slot == ev["slot"] + 1:
                ev["ms_left_in_slot"] = round(1000 * (now - ev["seen_ts"]), 1)
            if slot > ev["slot"] + FOLLOW_SLOTS:
                self._close(pool)
        for s in [s for s in self.slot_first if s < slot - 50]:
            self.slot_first.pop(s, None)
            self.slot_n.pop(s, None)

    def _close(self, pool):
        ev = self.open.pop(pool, None)
        if ev is None:
            return
        f = ev["follow"]
        ev["creator_buys_C"] = sum(1 for x in f if x[0] == 0 and x[2] == "creator" and x[3] == "buy")
        ev["other_buys_C"] = sum(1 for x in f if x[0] == 0 and x[2] == "other" and x[3] == "buy")
        ev["other_buys_C1_2"] = sum(1 for x in f if x[0] > 0 and x[2] == "other" and x[3] == "buy")
        self.n["closed"] += 1
        self.write(ev)

    def flush(self):
        for pool in list(self.open):
            self._close(pool)

    # -- layout check (call verify_loop on a daemon thread) ----------------------------------------------------
    def verify_one(self, pool):
        """Confirmed pool account vs the decoded create_pool accounts. Writes a 'verify' record."""
        rec = {"kind": "verify", "pool": pool, "ts": self.clock(), "ok": None, "why": None}
        try:
            raw = self.fetch(pool)
            if not raw:
                rec["why"] = "no account"
            elif ps is None:
                rec["why"] = "pumpswap.py not importable"
            else:
                p = ps.parse_pool(raw)
                exp = self._expected.pop(pool, None)
                if not p:
                    rec["ok"], rec["why"] = False, "not a SOL-pair pumpswap pool"
                elif not exp:
                    rec["why"] = "no decoded accounts kept"
                else:
                    chain = {"base_mint": p["base_mint"], "quote_mint": p["quote_mint"], "lp_mint": p["lp_mint"],
                             "base_vault": p["base_vault"], "quote_vault": p["quote_vault"],
                             "creator_acct": p["creator"], "coin_creator": p["coin_creator"]}
                    bad = [k for k in VERIFY_KEYS if chain[k] != exp[k]]
                    rec["ok"] = not bad
                    rec["fields_checked"] = list(VERIFY_KEYS)
                    rec["coin_creator_zero"] = p["handmade"]
                    if bad:
                        rec["why"] = "differ: " + ", ".join("%s chain %s decoded %s" % (k, chain[k], exp[k]) for k in bad)
        except Exception as e:
            rec["why"] = "fetch error %r" % (e,)
        self.n["verify_ok" if rec["ok"] else ("verify_bad" if rec["ok"] is False else "verify_unknown")] += 1
        self.write(rec)
        return rec

    def verify_loop(self, stop=None):
        while stop is None or not stop.is_set():
            if not self._verify_q:
                time.sleep(0.2)
                continue
            due, pool = self._verify_q[0]
            if self.clock() < due:
                time.sleep(0.1)
                continue
            self._verify_q.popleft()
            self.verify_one(pool)

    # -- summary ---------------------------------------------------------------------------------------------
    def _maybe_summary(self, now):
        if now - self._last_summary < SUMMARY_S:
            return
        self._last_summary = now
        top = ", ".join("%s x%d" % (h, c) for h, c in self.unknown.most_common(4))
        self.log("[creation] creates %d (hand-made SOL %d, closed %d) verify ok %d bad %d unknown %d | swaps unreadable %d | "
                 "other pumpswap discs: %s" % (self.n["creates"], self.n["handmade_creates"], self.n["closed"],
                                         self.n["verify_ok"], self.n["verify_bad"], self.n["verify_unknown"],
                                         self.n["swap_unreadable"], top or "none"))


def summarize(path):
    """Read a creation-events JSONL and print the latency budget, queue and layout check (box: creationsum)."""
    evs, ver = [], []
    with open(path) as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            (evs if r.get("kind") == "create" else ver if r.get("kind") == "verify" else []).append(r)

    def q(xs, p):
        xs = sorted(x for x in xs if x is not None)
        return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else None

    out = ["creations %d   layout check: ok %d, bad %d, unknown %d" % (
        len(evs), sum(1 for v in ver if v["ok"]), sum(1 for v in ver if v["ok"] is False),
        sum(1 for v in ver if v["ok"] is None))]
    for v in [v for v in ver if v["ok"] is False][:3]:
        out.append("  bad: %s %s" % (v["pool"][:10], v["why"]))
    if evs:
        into = [e["ms_into_slot"] for e in evs]
        left = [e["ms_left_in_slot"] for e in evs]
        out.append("ms into slot C when we saw the creation: p10 %s  median %s  p90 %s" % (q(into, .1), q(into, .5), q(into, .9)))
        out.append("ms left in slot C after we saw it:       p10 %s  median %s  p90 %s  (unknown %d)" % (
            q(left, .1), q(left, .5), q(left, .9), sum(1 for x in left if x is None)))
        n = len(evs)
        pct = lambda k: 100.0 * sum(1 for e in evs if k(e)) / n  # noqa: E731
        out.append("creation tx carries a buy itself: %.1f%%   creator buys later in C: %.1f%%   other wallets buy in C: "
                   "%.1f%%   other buys in C+1..C+2: %.1f%%" % (pct(lambda e: e["intx_buys"] > 0),
                                                              pct(lambda e: e.get("creator_buys_C", 0) > 0),
                                                              pct(lambda e: e.get("other_buys_C", 0) > 0),
                                                              pct(lambda e: e.get("other_buys_C1_2", 0) > 0)))
        lag = [x[4] for e in evs for x in e["follow"] if x[0] == 0 and x[2] == "creator" and x[3] == "buy"]
        olag = [x[4] for e in evs for x in e["follow"] if x[0] == 0 and x[2] == "other" and x[3] == "buy"]
        out.append("ms from creation to the creator's next buy in C: median %s;  to the first other buy in C: median %s" % (
            q(lag, .5), q(olag, .5)))
        sol = [e["sol_in"] / 1e9 for e in evs if e.get("sol_in")]
        out.append("seed SOL: median %s  p10 %s  p90 %s" % (q(sol, .5), q(sol, .1), q(sol, .9)))
    print("\n".join(out))
    return out


if __name__ == "__main__":
    import sys
    summarize(sys.argv[1] if len(sys.argv) > 1 else "creation-events.jsonl")
