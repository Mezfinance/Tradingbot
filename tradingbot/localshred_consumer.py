"""LocalShred consumer: transactions -> direct top-level pumpswap swaps -> per-pool per-slot
aggregate -> frontrun_live.Runner + precursor_gate -> fires jsonl.

This is the box's DIRECT decode (parity with absfast_tight's front_swap/front_feed/front_finalize)
moved into the repo so any transaction source can drive it -- the LocalShred entry-service gRPC tap on
the Nuremberg box (SHRED_DECODER.md "Nuremberg measurement runbook"), or a replay. It decodes ONLY
top-level direct pumpswap swaps -- the ~89% of the edge the vis-experiment kept -- and emits the SAME
fires jsonl the box writes to front-fires.jsonl ({pool, slot, eta, sym, m2, tier, token_mint}), so
tradingbot.frontrun_verify checks this decode against the Helius ground truth exactly as it checks the
box. That is the measurement gate: does the complete LocalShred feed reproduce the study where the
current reassembled feed (box-exact DIVERGED, 2026-11-22) does NOT.

The precursor gate is price- AND magnitude-free (all 18 predictors are sym/m2/m3 wallet-setup
motifs), so the per-slot aggregate needs only n_buys, n_sells and the ordered buy-side fee payers;
price / buy_sol / sell_sol / max_buy are fed 0.0 (harmless -- the box feeds them 0 too).

Direction = the box's post-fix orientation flip: a pumpswap swap instruction maps to a TOKEN buy/sell
through the pool orientation (token_is_base). On a SOL-as-base pool a token BUY arrives as the `sell`
instruction, so token_buy = (inst_buy == token_is_base). base_mint is the swap instruction's account
index 3, quote_mint index 4 (tradingbot.execution.pumpswap_direct.swap_accounts); token_is_base =
(base_mint != WSOL).

What is NOT here (the box-side I/O adapters -- see the runbook): the gRPC client of the proxy's
--grpc-service-port entry service [proto to confirm from dedicatednodes/shredstream-proxy], and the
solders/solana-py parse of each VersionedTransaction into the (program_id, account_indices, data)
view `decode_tx` takes. This module is the decode + aggregate + decision CORE, unit-tested without
either, so the adapters are a thin, box-local layer over a tested core.
"""
import json
import time
from typing import Callable, NamedTuple, Optional

try:                                  # in-package and standalone-on-the-box both work
    from . import frontrun_live, precursor_gate
except ImportError:                   # noqa: E722 -- box copy sits beside the two modules
    import frontrun_live
    import precursor_gate

PROGRAM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"   # pumpswap (== pumpswap_direct.PROGRAM / helius.PUMPSWAP_PROGRAM)
WSOL = "So11111111111111111111111111111111111111112"


def is_handmade(token: Optional[str]) -> bool:
    """A hand-made pumpswap pool: a token mint NOT ending in 'pump'. pump.fun tokens end in 'pump' and their
    graduations are pumpswap pools too, but the study and the box's launch_live scorer are hand-made ONLY (the
    creator holds the LP and can pull it), so the consumer matches that population -- scoring graduations the gate
    was never fit on is out-of-distribution (and part of the live over-firing)."""
    return bool(token) and not token.endswith("pump")

SELL = bytes([51, 230, 133, 164, 1, 127, 131, 173])        # pump_amm `sell` (== pumpswap_direct.SELL)
BUY_EXACT_QUOTE_IN = bytes([198, 46, 21, 82, 180, 217, 232, 112])  # pump_amm `buy_exact_quote_in`
BUY_BASE_OUT = bytes([102, 6, 61, 18, 1, 218, 235, 234])   # pump_amm `buy` (buy_base_out) = anchor global:buy
# The box's front_swap decodes these THREE (sell + both buys). buy_base_out is the DOMINANT buy path;
# omitting it undercounts buys so nearly every slot reads as net-sellers (sym 'S' -> a .S/BS flood with no
# new-wallet 'N' motifs -- the 2026-11-22 live symptom). The rarer variants buy_exact_in /
# sell_exact_quote_out the box does NOT decode, so they stay out too, keeping this an exact parity of the
# box's direct view (so frontrun-verify's only variable is the feed, not the discriminator set).
BUY_DISCS = frozenset({BUY_EXACT_QUOTE_IN, BUY_BASE_OUT})
# pump_amm v2 swaps (2026-11-28): Anchor sha256("global:<name>")[:8]. The big routers' flow moved to v2 (router
# study, docs/ROUTER_DECODE.md); a v1-only decode silently drops every direct v2 swap. Same account layout as v1
# (verified on the raw top-26 router fetch, 5880 v2 ixs, 17 accounts each: 0 = pool (the vault owner on all 200
# successful txs), 1 = user (== fee payer), 2 = global_config, 3 = base_mint, 4 = quote_mint), and the disc
# direction matched the payer's token-balance change on 474/474 txs, so the same orientation flip applies.
# The study's visibility tag (helius._top_level_pumpswap) is log-based and disc-agnostic, so the gate was fit
# WITH top-level v2 swaps; decoding them here closes a train/serve gap rather than opening one.
SELL_V2 = bytes.fromhex("5df6823ce7e940b2")                 # sell_v2
BUY_V2 = bytes.fromhex("b817ee6167c5d33d")                  # buy_v2
BUY_EXACT_QUOTE_IN_V2 = bytes.fromhex("c2ab1c46684d5b2f")   # buy_exact_quote_in_v2
SELL_DISCS = frozenset({SELL, SELL_V2})
BUY_DISCS_V2 = frozenset({BUY_V2, BUY_EXACT_QUOTE_IN_V2})
DIRECT_BUY_DISCS = BUY_DISCS | BUY_DISCS_V2                 # what classify_instruction decodes as a buy
V2_DISCS = frozenset({SELL_V2}) | BUY_DISCS_V2                # the v2 subset (for the v2 info line)

# Well-known infrastructure programs that sit as top-level instructions in a routed tx but are NOT the
# aggregator. Subtract these (and pumpswap itself) to attribute a dropped-CPI swap to the router program
# that carried it (Consumer.router_top / the Phase 0 breakdown: which aggregators to build a decoder for).
INFRA_PROGRAMS = frozenset({
    "ComputeBudget111111111111111111111111111111",
    "11111111111111111111111111111111",                      # System
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",            # SPL Token
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",            # Token-2022
    "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",           # Associated Token Account
    "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",            # Memo
    "Memo1UhkJRfHyvLMcVucJwxXeuD728EqVDDwQDxFMNo",            # Memo v1
})

DEFAULT_FLURRY_MIN = frontrun_live.DEFAULT_FLURRY_MIN


class Swap(NamedTuple):
    pool: str      # the pumpswap pool account (swap instruction account 0)
    token: str     # the non-WSOL mint of the pool (for the fires jsonl; frontrun_verify re-derives it anyway)
    is_buy: bool   # TOKEN buy (after the orientation flip), not the raw instruction kind
    payer: str     # tx fee payer (account_keys[0]) = the trading wallet, per the study
    v2: bool = False  # decoded from a pump_amm v2 instruction (buy_v2 / sell_v2 / buy_exact_quote_in_v2)


def classify_instruction(program_id: str, accts, data, account_keys, fee_payer) -> Optional[Swap]:
    """One top-level instruction -> a Swap, or None if it is not a direct pumpswap swap we decode.

    accts is the instruction's account-index list into account_keys; data is its instruction bytes
    (first 8 = Anchor discriminator). Returns None (never raises) on anything malformed."""
    if program_id != PROGRAM:
        return None
    try:
        if len(data) < 8:
            return None
        disc = bytes(data[:8])
        if disc in SELL_DISCS:
            inst_buy = False
        elif disc in DIRECT_BUY_DISCS:
            inst_buy = True
        else:
            return None
        if len(accts) < 5:                      # need pool (0) + base_mint (3) + quote_mint (4)
            return None
        pool = account_keys[accts[0]]
        base_mint = account_keys[accts[3]]
        quote_mint = account_keys[accts[4]]
    except (IndexError, TypeError, KeyError):
        return None
    base_is_sol = base_mint == WSOL
    quote_is_sol = quote_mint == WSOL
    if base_is_sol == quote_is_sol:              # need EXACTLY one WSOL side: a SOL-paired pool (box filter)
        return None                              # excludes USDC-paired and other non-SOL pools
    token_is_base = not base_is_sol              # the token is the non-WSOL mint
    token_buy = (inst_buy == token_is_base)      # the box flip: a SOL-base pool's token BUY is the `sell` ix
    token = base_mint if token_is_base else quote_mint
    return Swap(pool=pool, token=token, is_buy=token_buy, payer=fee_payer, v2=disc in V2_DISCS)


def decode_tx(account_keys, instructions, fee_payer=None):
    """Decode a transaction's TOP-LEVEL instructions into Swaps. `instructions` is a list of
    (program_id, account_indices, data); the caller (the box-side adapter) resolves each instruction's
    program-id index and passes only top-level instructions (the box's direct view excludes CPIs).
    fee_payer defaults to account_keys[0]."""
    if fee_payer is None:
        fee_payer = account_keys[0] if account_keys else None
    out = []
    for ins in instructions:
        program_id, accts, data = ins
        sw = classify_instruction(program_id, accts, data, account_keys, fee_payer)
        if sw is not None:
            out.append(sw)
    return out


class _PoolState:
    __slots__ = ("slot", "token", "n_buys", "n_sells", "buyers", "runner", "first_slot")

    def __init__(self, runner):
        self.slot = None
        self.token = None
        self.n_buys = 0
        self.n_sells = 0
        self.buyers = []
        self.runner = runner
        self.first_slot = None        # first slot we saw any swap for this pool (~creation for a fresh pool)


class Consumer:
    """Route decoded swaps into one frontrun_live.Runner PER POOL (each pool has its own wallet
    history), accumulate each pool's current active slot, and finalize (push to the runner -> gate) when
    that pool next trades in a later slot. On a gate fire, call on_fire(signal) with the box-jsonl fields
    attached. `runner_factory` is for tests; by default it builds a real Runner from the gate."""

    def __init__(self, gate, tier: str = "1", flurry_min: int = DEFAULT_FLURRY_MIN,
                 on_fire: Optional[Callable[[dict], None]] = None, runner_factory=None,
                 fresh_window_slots: int = 0, on_capture: Optional[Callable] = None,
                 handmade_only: bool = True, on_pool: Optional[Callable] = None, reserves=None,
                 is_armed: Optional[Callable] = None, route_classify: Optional[Callable] = None,
                 route_measure_only: bool = False, retire_margin_slots: Optional[int] = 10):
        self.gate = gate
        # Memory bound (12-21: the box runner grew ~150 MB/h and was OOM-killed at 1.25 GB): every pool's
        # _PoolState keeps a Runner whose SlotBank holds every buyer wallet it ever saw (seen set + run_cnt
        # Counter), and pools were never dropped, so mature wash pools grew without end. With the freshness gate
        # on, a pool can only fire within fresh_window_slots of its first sight and never if first seen during
        # warm-up, so its state is retired once it can no longer fire: the pool goes to _retired (pool -> None,
        # a few bytes) and later swaps on it are skipped (on_pool is not called again, so the box's vault
        # subscription logic is unchanged). None = never retire (old behaviour); off when the window is 0.
        self.retire_margin_slots = retire_margin_slots
        self._retired: dict = {}
        self._to_retire: list = []
        self.tier = str(tier)
        self.flurry_min = flurry_min
        self.on_fire = on_fire
        # on_pool(pool) fires once, the first time a (hand-made) pool is seen -> the box subscribes its vaults on
        # the WS reserve feed. `reserves` is a reserve_tracker.ReserveTracker: when set, each fire is stamped with
        # the box's current {sol, tok, reserve_slot} view (for the NET's revert cost + the SOL-drift validity).
        self.on_pool = on_pool
        self.reserves = reserves
        # Process ONLY hand-made pools (token mint not ending 'pump'), matching the study / launch_live scorer;
        # pump.fun graduations are out-of-distribution for the gate (and part of the over-firing). Off -> every pool.
        self.handmade_only = handmade_only
        # on_capture(pool, token, slot_rec) is called for EVERY finalized slot (not just fires): the per-slot
        # feature aggregate our decode produces. --capture mode writes these to fit the study on our own feed.
        self.on_capture = on_capture
        self._make_runner = runner_factory or (lambda: frontrun_live.Runner(gate, self.tier, flurry_min))
        self.pools: dict = {}
        # Freshness gate (the box's front_elig / pool_fresh equivalent). The precursor gate is fit only on
        # FRESH launch pools (first ~180s from creation); scoring mid-life pools is out-of-distribution and
        # floods on SB/BS/BB churn (the 2026-11-21 box bug), AND a mid-life fire diverges in frontrun-verify
        # for the wrong reason (our per-pool history starts mid-life, the Helius ground truth from creation).
        # So fire only on a pool that FIRST appeared after a warm-up of fresh_window_slots (confidence we
        # caught it from its start, not mid-life) and within fresh_window_slots of that first appearance.
        # 0 disables it (the raw core, for tests/replay); run_localshred.py sets ~450 (~180s at 0.4s/slot).
        self.fresh_window_slots = int(fresh_window_slots)
        self._start_slot = None
        # Helius sec-4 arm gate: is_armed(pool) -> True fires, anything else (False = confirmed not hand-made /
        # pulled, None = not read yet) suppresses. The box does ONE getAccountInfo at ~sec 4, pumpswap.arm_ok on
        # it, and keeps a {pool: bool} the callable reads; None (not provided) = no arm gate (tests/replay). The
        # bank still advances while unarmed, so a pool armed late fires on its later slots with full history.
        self.is_armed = is_armed
        # CPI-drop gauge (a count, not a fix -- CPI swaps are invisible to a top-level decode by construction).
        # direct_swaps = top-level pumpswap swaps we decoded; cpi_txs = txs where pumpswap was invoked but NOT at
        # top level (routed through an aggregator CPI), so this feed dropped the swap. The box health line reads them.
        self.direct_swaps = 0
        self.cpi_txs = 0
        # v2_swaps = the direct swaps that came from a v2 instruction. Every v2_log_s seconds on_tx prints one
        # 'v2 decoded' info line (cumulative counts) so the box log shows v2 working; 0 = off.
        self.v2_swaps = 0
        self.v2_log_s = 60.0
        self._v2_last = time.monotonic()
        # Phase 0 (router-breakdown): per dropped-CPI tx, tally the aggregator program id that carried it
        # (the non-infra, non-pumpswap top-level program). router_top() sizes which routers a CPI-aware
        # decoder must cover to recover the invisible swaps -- the Pareto set, not every router.
        self.cpi_routers: dict = {}
        # Phase 2 (router-aware recovery): route_classify(program, data, accounts, account_keys) ->
        # "buy"/"sell" (a validated top-router rule), "buyer_plus" (tail: recover the buyer, count a buy),
        # or "drop" (denylist / a pin-target without a validated rule -> never guess direction). Built by the
        # box from tradingbot.router_direction (kept out of this module to avoid a circular import). None =
        # off (the decode stays direct-only, existing behaviour). known_pools (via add_pool at discovery, and
        # every pool we decode) is the set a routed tx's accounts are intersected against to find its pool.
        self.route_classify = route_classify
        self.known_pools: dict = {}
        # Armed-scoped CPI gauge: the global cpi_txs/cpi_routers above count EVERY pumpswap-touching routed tx
        # in the firehose (mature pools, arb, routine aggregator flow) -- but the gate only fires on armed
        # pools, so those are the router set that actually matters. cpi_*_armed count routed CPIs only on a tx
        # that touches a tracked pool we would fire on (is_armed, else any known pool). Almost certainly a short
        # sniper-bot head, vs the 500+ whole-stream tail.
        self.cpi_txs_armed = 0
        self.cpi_routers_armed: dict = {}
        # Router recovery tally (route_classify set): one count per router instruction on a TRACKED pool, by
        # verdict (buy / sell / buyer_plus = tail, counted a buy / drop). route_measure_only=True tallies
        # but never feeds on_swap, so the gate and its fires are exactly as with recovery off.
        self.route_measure_only = route_measure_only
        self.route_counts: dict = {}
        self.route_tail: dict = {}             # buyer_plus verdicts by router program (route_tail_line)

    def _slot_rec(self, st: _PoolState) -> dict:
        # price/sol fields are 0.0: the precursor gate is price- and magnitude-free (sym/m2/m3 only).
        return {"slot": st.slot, "price": 0.0, "n_buys": st.n_buys, "buy_sol": 0.0, "max_buy": 0.0,
                "n_sells": st.n_sells, "sell_sol": 0.0, "buyers": list(st.buyers), "net_sol": 0.0}

    def _fresh_ok(self, signal_slot: int, st: _PoolState) -> bool:
        """True when a fire on `signal_slot` is on a genuinely fresh pool (see __init__). Window 0 = off."""
        w = self.fresh_window_slots
        if w <= 0:
            return True
        if self._start_slot is None or st.first_slot is None:
            return False
        if (st.first_slot - self._start_slot) < w:        # pool first seen during warm-up -> maybe mid-life
            return False
        return (signal_slot - st.first_slot) <= w          # and the fire is within the fresh window

    def _never_fires(self, st: _PoolState, slot: Optional[int] = None) -> bool:
        """True once this pool can never fire again under the freshness gate (so its state can go)."""
        w, m = self.fresh_window_slots, self.retire_margin_slots
        if w <= 0 or m is None or self._start_slot is None or st.first_slot is None:
            return False
        if (st.first_slot - self._start_slot) < w:        # first seen during warm-up: _fresh_ok is always False
            return True
        return slot is not None and (slot - st.first_slot) > w + m

    def _retire(self, pool: str) -> None:
        self.pools.pop(pool, None)
        self._retired[pool] = None

    def mem_line(self) -> str:
        """Sizes of the per-pool state (box log, next to the 'v2 decoded' line)."""
        wallets = sum(len(st.runner.bank.seen) for st in self.pools.values()
                      if getattr(getattr(st.runner, "bank", None), "seen", None) is not None)
        return "consumer state: pools %d retired %d known %d wallets %d cpi_routers %d" % (
            len(self.pools), len(self._retired), len(self.known_pools), wallets, len(self.cpi_routers))

    def _flush(self, pool: str, st: _PoolState) -> Optional[dict]:
        if st.slot is None:
            return None
        signal_slot = st.slot
        rec = self._slot_rec(st)
        if self.on_capture:
            self.on_capture(pool, st.token, rec)           # record the per-slot feature aggregate (for --capture)
        sig = st.runner.on_slot(rec)                        # advance the bank (keep tracking) even if suppressed
        st.slot = None
        st.n_buys = 0
        st.n_sells = 0
        st.buyers = []
        if self._never_fires(st, signal_slot):
            # can't fire any more: drop its bank (memory bound). Deferred to the next swap, so a caller
            # iterating self.pools while flushing never sees the dict change size under it.
            self._to_retire.append(pool)
            return None
        if not sig or not self._fresh_ok(signal_slot, st):
            return None
        if self.is_armed is not None and not self.is_armed(pool):
            return None                                      # Helius arm gate: only confirmed hand-made pools fire
        sig = dict(sig)
        sig["pool"] = pool
        sig["slot"] = sig["signal_slot"]
        if st.token:
            sig["token_mint"] = st.token
        if self.reserves is not None:
            sig.update(self.reserves.stamp(pool))            # {sol, tok, reserve_slot} at the fire (box WS view)
        if self.on_fire:
            self.on_fire(sig)
        return sig

    def add_pool(self, pool: str, token: Optional[str] = None) -> None:
        """Register a discovered pool -> its token so a routed swap on it (whose only instruction is the
        router's, not pumpswap's) can be attributed by intersecting the tx's accounts with this set. The box
        calls this at discovery/enroll, so a pool whose FIRST activity is routed is still caught."""
        if pool and (token or pool not in self.known_pools):
            self.known_pools[pool] = token

    def on_swap(self, slot: int, pool: str, token: Optional[str], is_buy: bool, payer) -> Optional[dict]:
        if self._start_slot is None:
            self._start_slot = slot
        if self.handmade_only and not is_handmade(token):
            return None                                  # skip pump.fun graduations: the gate is hand-made only
        if self._to_retire:
            for p in self._to_retire:
                self._retire(p)
            self._to_retire = []
        if pool in self._retired:
            return None                                  # past its fire window: state dropped (memory bound)
        st = self.pools.get(pool)
        if st is None:
            self.known_pools.setdefault(pool, token)     # any pool we track is recoverable for routed swaps
            if self.on_pool:
                self.on_pool(pool)                           # first sight -> box subscribes this pool's vaults
            st = _PoolState(None)
            st.first_slot = slot
            if self._never_fires(st):                        # first seen during warm-up: never fires, keep no bank
                self._retired[pool] = None
                return None
            st.runner = self._make_runner()
            self.pools[pool] = st
        fired = None
        if st.slot is not None and slot != st.slot:      # pool advanced -> close the active slot it held
            fired = self._flush(pool, st)
        if st.slot is None:
            st.slot = slot
        if token and not st.token:
            st.token = token
        if is_buy:
            st.n_buys += 1
            st.buyers.append(payer)
        else:
            st.n_sells += 1
        return fired

    def on_tx(self, slot: int, account_keys, instructions, fee_payer=None) -> list:
        fires = []
        swaps = decode_tx(account_keys, instructions, fee_payer)
        self.direct_swaps += len(swaps)
        self.v2_swaps += sum(1 for sw in swaps if sw.v2)
        if self.v2_log_s:
            now = time.monotonic()
            if now - self._v2_last >= self.v2_log_s:
                self._v2_last = now
                print(self.v2_line(), flush=True)
                if self.route_classify is not None:
                    print(self.route_line(), flush=True)
                print(self.mem_line(), flush=True)
        # CPI drop: pumpswap was invoked in this tx (its program id is in the account list) but there is no
        # top-level pumpswap instruction to decode -> the swap was routed through an aggregator CPI (a compiled
        # message carries no inner instructions), so we drop it. A proxy count of the invisible CPI swaps.
        if PROGRAM in account_keys and not any(ins[0] == PROGRAM for ins in instructions):
            self.cpi_txs += 1
            routers = {ins[0] for ins in instructions} - INFRA_PROGRAMS - {PROGRAM}
            for pid in routers:
                self.cpi_routers[pid] = self.cpi_routers.get(pid, 0) + 1
            apool = next((k for k in account_keys if k in self.known_pools), None)   # a pool we track?
            if apool is not None and (self.is_armed is None or self.is_armed(apool)):   # ...and would fire on
                self.cpi_txs_armed += 1
                for pid in routers:
                    self.cpi_routers_armed[pid] = self.cpi_routers_armed.get(pid, 0) + 1
            if self.route_classify is not None:          # Phase 2: recover the routed swap (two-tier)
                payer = fee_payer if fee_payer is not None else (account_keys[0] if account_keys else None)
                for ins in instructions:
                    f = self._recover_routed(slot, ins, account_keys, payer)
                    if f:
                        fires.append(f)
        for sw in swaps:
            f = self.on_swap(slot, sw.pool, sw.token, sw.is_buy, sw.payer)
            if f:
                fires.append(f)
        return fires

    def _recover_routed(self, slot, ins, account_keys, payer) -> Optional[dict]:
        """One top-level router instruction of a routed tx -> an on_swap, when route_classify gives a
        direction (or buyer_plus) AND one of this instruction's accounts is a tracked pool. "drop"
        (denylist / unpinned pin-target / an abstaining rule) -> nothing, never a guessed direction."""
        program_id, accts, data = ins
        if program_id == PROGRAM or program_id in INFRA_PROGRAMS:
            return None
        pool = token = None
        for a in accts:                                      # the pumpswap pool is passed to the CPI, so it is
            if 0 <= a < len(account_keys):                   # among this router instruction's own accounts
                k = account_keys[a]
                if k in self.known_pools:
                    pool, token = k, self.known_pools[k]
                    break
        if pool is None:
            return None                                      # pool not tracked (not discovered / not ours)
        verdict = self.route_classify(program_id, data, accts, account_keys, token)   # token for mint_order rules
        self.route_counts[verdict] = self.route_counts.get(verdict, 0) + 1
        if verdict == "buyer_plus":                         # which unruled routers fill the tail
            self.route_tail[program_id] = self.route_tail.get(program_id, 0) + 1
        if self.route_measure_only:
            return None                                      # measure only: count, never feed the gate
        if verdict not in ("buy", "sell", "buyer_plus"):
            return None                                      # "drop" / unknown -> skip (conservative)
        return self.on_swap(slot, pool, token, verdict != "sell", payer)

    def v2_line(self) -> str:
        """The 'v2 decoded' info line: cumulative v2 swaps out of all direct swaps decoded."""
        pct = 100.0 * self.v2_swaps / self.direct_swaps if self.direct_swaps else 0.0
        return "v2 decoded: %d of %d direct swaps (%.1f%%)" % (self.v2_swaps, self.direct_swaps, pct)

    def route_line(self) -> str:
        """The 'routed' info line: router instructions on tracked pools, by verdict (cumulative)."""
        c = self.route_counts
        n = sum(c.values())
        rec = c.get("buy", 0) + c.get("sell", 0)
        pct = 100.0 * rec / n if n else 0.0
        return ("routed (tracked pools): buy=%d sell=%d tail=%d drop=%d -> rule-decoded %d of %d (%.1f%%)%s"
                % (c.get("buy", 0), c.get("sell", 0), c.get("buyer_plus", 0), c.get("drop", 0), rec, n, pct,
                   " [measure only]" if self.route_measure_only else " [feeding the gate]")
                + self.route_tail_line())

    def route_tail_line(self, n: int = 6) -> str:
        """Top unruled routers behind the tail count (short ids), so the next raw fetch targets them."""
        top = sorted(self.route_tail.items(), key=lambda kv: kv[1], reverse=True)[:n]
        return ("  tail top: " + " ".join("%s=%d" % (k[:8], v) for k, v in top)) if top else ""

    def router_top(self, n: int = 5):
        """Top aggregator programs by dropped-CPI tx count (Phase 0 sizing): which routers carry the
        invisible swaps, so a CPI-aware decoder covers the Pareto set rather than every router."""
        return sorted(self.cpi_routers.items(), key=lambda kv: kv[1], reverse=True)[:n]

    def flush_all(self) -> list:
        """Finalize every pool's held slot. For a bounded replay; live trading instead sweeps all pools
        at each global N->N+1 boundary so the N+1 entry window isn't missed (box-side concern)."""
        fires = []
        for pool, st in list(self.pools.items()):
            f = self._flush(pool, st)
            if f:
                fires.append(f)
        return fires


def fire_line(sig: dict) -> dict:
    """The box's front-fires.jsonl record for one fire."""
    rec = {"pool": sig.get("pool"), "slot": sig.get("signal_slot", sig.get("slot")),
           "eta": sig.get("eta"), "sym": sig.get("sym"), "m2": sig.get("m2"), "tier": sig.get("tier")}
    if sig.get("token_mint"):
        rec["token_mint"] = sig["token_mint"]
    for k in ("sol", "tok", "reserve_slot"):                 # box WS reserve stamp, when the feed is wired
        if sig.get(k) is not None:
            rec[k] = sig[k]
    return rec


def jsonl_writer(path: str) -> Callable[[dict], None]:
    """An on_fire callback that appends one fire_line per fire to `path` (the shape frontrun-verify reads)."""
    def _write(sig):
        with open(path, "a") as fh:
            fh.write(json.dumps(fire_line(sig)) + "\n")
    return _write


def load_gate(path: str):
    return precursor_gate.load(path)


def fire_consumer(gate_path: str, fires_path: str, fresh_window_slots: int = 450,
                  tier: str = "1", flurry_min: int = DEFAULT_FLURRY_MIN) -> "Consumer":
    """Build a Consumer in FIRE mode: load the precursor gate from `gate_path` and append each fire (the box
    front-fires.jsonl shape, {pool, slot, eta, sym, m2, tier, token_mint}) to `fires_path`. Feed it the SAME
    transaction stream capture mode uses -- `localshred_tap.consume_stream(stream, consumer)` on the box.

    This is the live counterpart of CaptureSink: capture fit the gate on our own feed, fire runs that gate.
    `fresh_window_slots` ~450 (~180s at 0.4s/slot) matches the capture/fresh window so it fires only on fresh
    launch pools (the gate's population); 0 disables the freshness gate (tests/replay). The lazy per-pool flush
    (a pool's slot finalizes when it next trades) is fine for MEASUREMENT (the fire is logged with its correct
    signal_slot); a real-money N+1 entry needs the box-side global-slot sweep (see Consumer.flush_all)."""
    gate = load_gate(gate_path)
    return Consumer(gate, tier=tier, flurry_min=flurry_min,
                    on_fire=jsonl_writer(fires_path),
                    fresh_window_slots=fresh_window_slots, handmade_only=True)


class CaptureSink:
    """Collects the per-slot feature aggregates (Consumer.on_capture) of FRESH pools and emits one feature rec
    per pool: {pool, token_mint, create_ts, slots:[[sec, slot, n_buys, n_sells, buyers], ...]}. These are OUR
    decode's features; localshred-merge backfills the price path from Helius -> flurry-study --flows fits the gate
    on our own feed (train = serve). A pool first seen during the warm-up is skipped (it may be mid-life, so its
    history doesn't start at creation); each pool is trimmed to its first `span_s` and emitted when it ages out."""

    def __init__(self, write: Callable[[dict], None], span_s: float = 180.0, warm_s: float = 180.0,
                 min_slots: int = 3, clock: Optional[Callable[[], float]] = None,
                 wall: Optional[Callable[[], float]] = None):
        self.write = write
        self.span_s = span_s
        self.warm_s = warm_s
        self.min_slots = min_slots
        self._clock = clock or time.monotonic
        self._wall = wall or time.time
        self.start = self._clock()
        self.pools: dict = {}
        self.written = 0

    def on_capture(self, pool: str, token: Optional[str], rec: dict) -> None:
        now = self._clock()
        p = self.pools.get(pool)
        if p is None:
            if now - self.start < self.warm_s:              # warm-up: skip pools first seen early (maybe mid-life)
                return
            p = self.pools[pool] = {"first": now, "create_ts": self._wall(), "token": token, "slots": []}
        if token and not p["token"]:
            p["token"] = token
        if now - p["first"] <= self.span_s:
            p["slots"].append([round(now - p["first"], 2), rec["slot"],
                               rec["n_buys"], rec["n_sells"], list(rec["buyers"])])
        for done in [k for k, q in self.pools.items() if now - q["first"] > self.span_s + 5]:
            self._emit(done, self.pools.pop(done))

    def _emit(self, pool: str, p: dict) -> None:
        if len(p["slots"]) < self.min_slots or not p["token"]:
            return
        self.write({"pool": pool, "token_mint": p["token"], "create_ts": p["create_ts"], "slots": p["slots"]})
        self.written += 1

    def close(self) -> None:
        for pool in list(self.pools):
            self._emit(pool, self.pools.pop(pool))
