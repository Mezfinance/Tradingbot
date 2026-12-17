"""Graduation crank (12-16, Jerome: 'we're doing it, without risk there's no reward'). Builds ONE transaction that
cranks pump.fun MigrateV2 for a curve that just completed AND buys the new pumpswap pool right behind it, so our buy
is the first trade in the pool. Box-flat beside creation_probe.py / grad_probe.py (it imports both).

This file is step 2 of the crank build: the account maths, the instruction, the one-tx crank+buy and a box selftest.
Nothing here sends a transaction. The armed path (fire on completion, routes, sell at +5 min) comes after the selftest
reads clean.

MigrateV2 accounts (pump IDL, github.com/pump-fun/pump-public-docs idl/pump.json, read 12-16): 27 accounts, the only
signer is `user` (permissionless crank); every other account is a PDA of the mint, a fixed program or the
withdraw_authority stored in pump's Global account (byte 113). The pool is pump_amm PDA
["pool", u16 0, pool_authority, base_mint, quote_mint] with pool_authority = pump PDA ["pool-authority", base_mint].

    python grad_crank.py accounts MINT              derived MigrateV2 accounts for MINT (needs the RPC for globals)
    python grad_crank.py selftest [SIG|MINT ...]    rebuild real migrations from the mint alone and compare every
                                                    account; then simulate our crank+buy tx (expects the program to
                                                    refuse it as already migrated, i.e. every account check passed)
                                                    and print its size. Default: newest ok rows in grad-events.jsonl.
    python grad_crank.py alt-show                   sniper wallet's lookup table vs the addresses the txs need
    python grad_crank.py alt-create [--send]        create the table (needs the funded GRAD_KEY wallet; real SOL only
                                                    with --send AND CONFIRM=1), address saved to grad_alt.json
    python grad_crank.py alt-extend [--send]        add the missing addresses (20 per tx)
    python grad_crank.py migcheck [grad-arm.jsonl] [N] | SIG...   real migrate_v2 accounts vs ours + extras (6027)
"""
from __future__ import annotations

import base64
import json
import time
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.join(HERE, "..")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:  # box-flat first
    import creation_probe as cp  # type: ignore
except Exception:  # pragma: no cover
    from tradingbot import creation_probe as cp  # type: ignore

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
PUMP_AMM = cp.PROGRAM
WSOL = cp.WSOL
TOKEN = cp.TOKEN
TOKEN_2022 = cp.TOKEN_2022
ATA_PROGRAM = cp.ATA_PROGRAM
SYSTEM = cp.SYSTEM
RENT = "SysvarRent111111111111111111111111111111111"
MIGRATE_V2 = bytes.fromhex("bbcb121fceedfe29")
TX_LIMIT = 1232
RECENT_BLOCKHASHES = "SysvarRecentB1ockHashes11111111111111111111"  # nonce advance reads it; ALT-able

NAMES = ["global", "withdraw_authority", "base_mint", "quote_mint", "bonding_curve", "associated_base_bonding_curve",
         "associated_quote_bonding_curve", "user", "system_program", "pump_amm", "pool", "pool_authority",
         "pool_authority_mint_account", "pool_authority_quote_account", "amm_global_config", "lp_mint",
         "user_pool_token_account", "pool_base_token_account", "pool_quote_token_account", "base_token_program",
         "quote_token_program", "token_2022_program", "associated_token_program", "pump_amm_event_authority", "rent",
         "event_authority", "program"]
# 12-17: every real migrate_v2 carries 2 remaining accounts (29 total; ours had 27 -> 6027 NotEnoughRemainingAccounts).
# Best match in the pump_amm IDL: init_boost's boost_vault_authority (PDA ['boost_vault', pool], read-only) and
# boost_vault (its quote ATA, writable) - migrate_v2 creating the pool's boost (Pool.virtual_quote_reserves).
# Checked against real txs by `migcheck` (extras compared after the 27 named accounts).
EXTRA_NAMES = ["boost_vault_authority", "boost_vault"]
WRITABLE = {"boost_vault", "withdraw_authority", "bonding_curve", "associated_base_bonding_curve", "associated_quote_bonding_curve",
            "user", "pool", "pool_authority", "pool_authority_mint_account", "pool_authority_quote_account", "lp_mint",
            "user_pool_token_account", "pool_base_token_account", "pool_quote_token_account"}


def pump_global():
    return cp.pda([b"global"], PUMP)


def parse_pump_global(raw: bytes) -> dict | None:
    """pump Global: disc 8, initialized bool, authority, fee_recipient, 5 x u64, withdraw_authority (113),
    enable_migrate (145), pool_migration_fee u64 (146)."""
    if not raw or len(raw) < 154:
        return None
    out = {"fee_recipient": cp.b58encode(raw[41:73]),
           "withdraw_authority": cp.b58encode(raw[113:145]), "enable_migrate": bool(raw[145]),
           "pool_migration_fee": int.from_bytes(raw[146:154], "little"), "reserved_recipients": []}
    # IDL Global: creator_fee_bps (154), fee_recipients 7 (162), set_creator_authority (386),
    # admin_set_creator_authority (418), create_v2_enabled (450), whitelist_pda (451), reserved_fee_recipient (483),
    # mayhem_mode_enabled (515), reserved_fee_recipients 7 (516..740). Mayhem-mode curves pay these.
    if len(raw) >= 740:
        keys = [cp.b58encode(raw[483:515])] + [cp.b58encode(raw[516 + 32 * i:548 + 32 * i]) for i in range(7)]
        out["reserved_recipients"] = [k for k in keys if k != cp.NO_KEY]
        # 12-17: the 7 normal fee_recipients (162..386), candidates for the dry run's funded stand-in payer
        fr = [cp.b58encode(raw[162 + 32 * i:194 + 32 * i]) for i in range(7)]
        out["fee_recipients"] = [k for k in fr if k != cp.NO_KEY]
    # 12-17 (pump IDL + docs FEE_RECIPIENTS.md): is_cashback_enabled (740), buyback_fee_recipients 8 (741..997),
    # buyback_basis_points u64 (997). The curve buy now pays a buyback fee: legacy `buy` without a buyback
    # recipient failed the box sim with 6062 BuybackFeeRecipientMissing, so the completing buy uses buy_v2.
    out["buyback_recipients"] = []
    if len(raw) >= 1005:
        keys = [cp.b58encode(raw[741 + 32 * i:773 + 32 * i]) for i in range(8)]
        out["buyback_recipients"] = [k for k in keys if k != cp.NO_KEY]
        out["buyback_bps"] = int.from_bytes(raw[997:1005], "little")
    return out


def parse_amm_reserved(raw: bytes) -> list:
    """pump_amm GlobalConfig reserved_fee_recipient (385) + reserved_fee_recipients 7 (418..642): the protocol fee
    recipients a MAYHEM-mode pool must be paid to (a normal recipient there = 6013 InvalidProtocolFeeRecipient)."""
    if not raw or len(raw) < 642:
        return []
    keys = [cp.b58encode(raw[385:417])] + [cp.b58encode(raw[418 + 32 * i:450 + 32 * i]) for i in range(7)]
    return [k for k in keys if k != cp.NO_KEY]


def parse_curve(raw: bytes) -> dict | None:
    """BondingCurve: disc 8, virtual_token, virtual_quote, real_token, real_quote, total_supply, complete (48),
    creator (49..81), is_mayhem (81), is_cashback (82), quote_mint (83..115)."""
    if not raw or len(raw) < 81:
        return None
    u = lambda o: int.from_bytes(raw[o:o + 8], "little")  # noqa: E731
    out = {"virtual_token": u(8), "virtual_quote": u(16), "real_token": u(24), "real_quote": u(32),
           "complete": bool(raw[48]), "creator": cp.b58encode(raw[49:81])}
    if len(raw) >= 83:
        out["is_mayhem"], out["is_cashback"] = bool(raw[81]), bool(raw[82])
    if len(raw) >= 115:
        q = cp.b58encode(raw[83:115])
        out["quote_mint"] = WSOL if q == cp.NO_KEY else q
    return out


def derive(mint, user, withdraw_authority, base_prog=TOKEN, quote_mint=WSOL, quote_prog=TOKEN) -> dict:
    """Every MigrateV2 account from the mint (IDL seeds)."""
    k = cp.key
    curve = cp.pda([b"bonding-curve", k(mint)], PUMP)
    pool_auth = cp.pda([b"pool-authority", k(mint)], PUMP)
    pool = cp.pda([b"pool", bytes(2), k(pool_auth), k(mint), k(quote_mint)], PUMP_AMM)
    lp_mint = cp.pda([b"pool_lp_mint", k(pool)], PUMP_AMM)
    return {
        "global": pump_global(), "withdraw_authority": withdraw_authority, "base_mint": mint, "quote_mint": quote_mint,
        "bonding_curve": curve, "associated_base_bonding_curve": cp.ata(curve, base_prog, mint),
        "associated_quote_bonding_curve": cp.ata(curve, quote_prog, quote_mint), "user": user,
        "system_program": SYSTEM, "pump_amm": PUMP_AMM, "pool": pool, "pool_authority": pool_auth,
        "pool_authority_mint_account": cp.ata(pool_auth, base_prog, mint),
        "pool_authority_quote_account": cp.ata(pool_auth, quote_prog, quote_mint),
        "amm_global_config": cp.pda([b"global_config"], PUMP_AMM), "lp_mint": lp_mint,
        "user_pool_token_account": cp.ata(pool_auth, TOKEN_2022, lp_mint),
        "pool_base_token_account": cp.ata(pool, base_prog, mint),
        "pool_quote_token_account": cp.ata(pool, quote_prog, quote_mint),
        "base_token_program": base_prog, "quote_token_program": quote_prog, "token_2022_program": TOKEN_2022,
        "associated_token_program": ATA_PROGRAM, "pump_amm_event_authority": cp.pda([b"__event_authority"], PUMP_AMM),
        "rent": RENT, "event_authority": cp.pda([b"__event_authority"], PUMP), "program": PUMP,
        "boost_vault_authority": cp.pda([b"boost_vault", k(pool)], PUMP_AMM),
        "boost_vault": cp.ata(cp.pda([b"boost_vault", k(pool)], PUMP_AMM), quote_prog, quote_mint)}


def migrate_ix(acc: dict):
    from solders.instruction import AccountMeta, Instruction
    from solders.pubkey import Pubkey
    P = Pubkey.from_string
    return Instruction(P(PUMP), MIGRATE_V2,
                       [AccountMeta(P(acc[n]), n == "user", n in WRITABLE) for n in NAMES + EXTRA_NAMES])


def event_for(acc: dict) -> dict:
    """grad_probe.state_for input built from the derived accounts."""
    return {"mint": acc["base_mint"], "quote_mint": acc["quote_mint"], "pool": acc["pool"],
            "base_vault": acc["pool_base_token_account"], "quote_vault": acc["pool_quote_token_account"]}


PUMP_INIT_UVA = bytes.fromhex("5e06ca73ff60e8b7")  # pump init_user_volume_accumulator (no args)
PUMP_BUY = bytes.fromhex("66063d1201daebea")  # pump (curve) buy: amount, max_sol_cost, track_volume, partial_fill


def curve_buy_accounts(mint, user, creator, fee_recipient, base_prog=TOKEN) -> list:
    """pump curve `buy` accounts in IDL order (name, writable)."""
    k = cp.key
    curve = cp.pda([b"bonding-curve", k(mint)], PUMP)
    return [("global", pump_global(), False), ("fee_recipient", fee_recipient, True), ("mint", mint, False),
            ("bonding_curve", curve, True), ("associated_bonding_curve", cp.ata(curve, base_prog, mint), True),
            ("associated_user", cp.ata(user, base_prog, mint), True), ("user", user, True),
            ("system_program", SYSTEM, False), ("token_program", base_prog, False),
            ("creator_vault", cp.pda([b"creator-vault", k(creator)], PUMP), True),
            ("event_authority", cp.pda([b"__event_authority"], PUMP), False), ("program", PUMP, False),
            ("global_volume_accumulator", cp.pda([b"global_volume_accumulator"], PUMP), False),
            ("user_volume_accumulator", cp.pda([b"user_volume_accumulator", k(user)], PUMP), True),
            ("fee_config", cp.pda([b"fee_config", k(PUMP)], cp.FEE_PROGRAM), False),
            ("fee_program", cp.FEE_PROGRAM, False)]


def curve_buy_ix(mint, user, creator, fee_recipient, amount, max_sol_cost, partial_fill=True, base_prog=TOKEN):
    """Completing buy on the curve: ask for `amount` tokens (the curve's remaining real_token), pay at most
    max_sol_cost lamports; partial_fill takes whatever is left if someone else bought first."""
    from solders.instruction import AccountMeta, Instruction
    from solders.pubkey import Pubkey
    P = Pubkey.from_string
    data = PUMP_BUY + int(amount).to_bytes(8, "little") + int(max_sol_cost).to_bytes(8, "little") + bytes([1, 1 if partial_fill else 0])
    return Instruction(P(PUMP), data, [AccountMeta(P(a), n == "user", w)
                                       for n, a, w in curve_buy_accounts(mint, user, creator, fee_recipient, base_prog)])


PUMP_BUY_V2 = bytes([184, 23, 238, 97, 103, 197, 211, 61])  # pump buy_v2: amount, max_sol_cost, partial_fill


def curve_buy_v2_accounts(mint, user, creator, fee_recipient, buyback_recipient, base_prog=TOKEN,
                          quote_mint=None, quote_prog=None) -> list:
    """pump `buy_v2` accounts in IDL / docs/instructions/BUY.md order (name, address, writable). SOL-paired coins
    pass wrapped SOL as quote mint (legacy token program)."""
    k = cp.key
    q = quote_mint or WSOL
    qp = quote_prog or TOKEN
    curve = cp.pda([b"bonding-curve", k(mint)], PUMP)
    vault = cp.pda([b"creator-vault", k(creator)], PUMP)
    uva = cp.pda([b"user_volume_accumulator", k(user)], PUMP)
    return [("global", pump_global(), False), ("base_mint", mint, False), ("quote_mint", q, False),
            ("base_token_program", base_prog, False), ("quote_token_program", qp, False),
            ("associated_token_program", cp.ATA_PROGRAM, False),
            ("fee_recipient", fee_recipient, True),
            ("associated_quote_fee_recipient", cp.ata(fee_recipient, qp, q), True),
            ("buyback_fee_recipient", buyback_recipient, True),
            ("associated_quote_buyback_fee_recipient", cp.ata(buyback_recipient, qp, q), True),
            ("bonding_curve", curve, True), ("associated_base_bonding_curve", cp.ata(curve, base_prog, mint), True),
            ("associated_quote_bonding_curve", cp.ata(curve, qp, q), True),
            ("user", user, True), ("associated_base_user", cp.ata(user, base_prog, mint), True),
            ("associated_quote_user", cp.ata(user, qp, q), True),
            ("creator_vault", vault, True), ("associated_creator_vault", cp.ata(vault, qp, q), True),
            ("sharing_config", cp.pda([b"sharing-config", k(mint)], cp.FEE_PROGRAM), False),
            ("global_volume_accumulator", cp.pda([b"global_volume_accumulator"], PUMP), False),
            ("user_volume_accumulator", uva, True), ("associated_user_volume_accumulator", cp.ata(uva, qp, q), True),
            ("fee_config", cp.pda([b"fee_config", k(PUMP)], cp.FEE_PROGRAM), False),
            ("fee_program", cp.FEE_PROGRAM, False), ("system_program", SYSTEM, False),
            ("event_authority", cp.pda([b"__event_authority"], PUMP), False), ("program", PUMP, False)]


def curve_buy_v2_ix(mint, user, creator, fee_recipient, buyback_recipient, amount, max_sol_cost, partial_fill=True,
                    base_prog=TOKEN):
    """Completing curve buy via buy_v2 (amount, max_sol_cost, partial_fill OptionBool); needs a buyback recipient."""
    from solders.instruction import AccountMeta, Instruction
    from solders.pubkey import Pubkey
    P = Pubkey.from_string
    data = (PUMP_BUY_V2 + int(amount).to_bytes(8, "little") + int(max_sol_cost).to_bytes(8, "little")
            + bytes([1 if partial_fill else 0]))
    accs = curve_buy_v2_accounts(mint, user, creator, fee_recipient, buyback_recipient, base_prog)
    return Instruction(P(PUMP), data, [AccountMeta(P(a), n == "user", w) for n, a, w in accs])


PUMP_SELL_V2 = bytes([93, 246, 130, 60, 231, 233, 64, 178])  # pump sell_v2: amount, min_sol_output (IDL 12-17)


def curve_sell_v2_ix(mint, user, creator, fee_recipient, buyback_recipient, amount, min_sol_out=1, base_prog=TOKEN):
    """12-17 Jerome ride bail: sell our bag back into a curve our buy did NOT complete. sell_v2 accounts = buy_v2's
    minus global_volume_accumulator (26, IDL order and writability checked against idl/pump.json 12-17)."""
    from solders.instruction import AccountMeta, Instruction
    from solders.pubkey import Pubkey
    P = Pubkey.from_string
    accs = [x for x in curve_buy_v2_accounts(mint, user, creator, fee_recipient, buyback_recipient, base_prog)
            if x[0] != "global_volume_accumulator"]
    data = PUMP_SELL_V2 + int(amount).to_bytes(8, "little") + int(min_sol_out).to_bytes(8, "little")
    return Instruction(P(PUMP), data, [AccountMeta(P(a), n == "user", w) for n, a, w in accs])


def init_uva_ix(user):
    """pump init_user_volume_accumulator(payer=user, user): the curve buy needs our user_volume_accumulator to exist."""
    from solders.instruction import AccountMeta, Instruction
    from solders.pubkey import Pubkey
    P = Pubkey.from_string
    accs = [(user, True, True), (user, False, False),
            (cp.pda([b"user_volume_accumulator", cp.key(user)], PUMP), False, True), (SYSTEM, False, False),
            (cp.pda([b"__event_authority"], PUMP), False, False), (PUMP, False, False)]
    return Instruction(P(PUMP), PUMP_INIT_UVA, [AccountMeta(P(a), s, w) for a, s, w in accs])


def complete_cost(curve: dict, fee_bps=125) -> dict:
    """SOL to buy the curve's remaining real_token at its virtual reserves (constant product) + fee estimate.
    fee_bps is an estimate (protocol + creator); the tx caps the spend with max_sol_cost."""
    vt, vq, rt = curve["virtual_token"], curve["virtual_quote"], curve["real_token"]
    if rt <= 0 or vt <= rt:
        return {"tokens": 0, "lamports": 0, "with_fee": 0}
    lam = vq * rt // (vt - rt) + 1
    return {"tokens": rt, "lamports": lam, "with_fee": lam * (10_000 + fee_bps) // 10_000}


def complete_crank_buy_ixs(builder, acc, st, creator, fee_recipient, complete_amount, complete_max_sol,
                           lamports, min_out, micro, cu, tip=None, init_uva=False, buyback_recipient=None):
    """ONE tx: [advance?] + budget + [tip] + completing curve buy + MigrateV2 + pool buy (Jerome 12-16: buy the
    last step of the curve, crank it and buy behind it atomically, so no one watching for completed curves
    can crank in between). Atomic everywhere, also on the non-Jito routes."""
    head_n = (1 if builder.nonce_pub else 0) + 2 + (1 if tip else 0)
    ixs = crank_buy_ixs(builder, acc, st, lamports, min_out, micro, cu, tip=tip)
    if buyback_recipient:
        cb = curve_buy_v2_ix(acc["base_mint"], builder.me, creator, fee_recipient, buyback_recipient,
                             complete_amount, complete_max_sol, base_prog=acc["base_token_program"])
    else:
        cb = curve_buy_ix(acc["base_mint"], builder.me, creator, fee_recipient, complete_amount, complete_max_sol,
                          base_prog=acc["base_token_program"])
    # 12-17 dry run: curve buy 3012 AccountNotInitialized = our token account (associated_user) did not exist yet:
    # the pool buy's ATA create came AFTER the curve buy. Create it (idempotent) first; the later create is a no-op.
    pre = [builder.create_ata_ix(cp.ata(builder.me, acc["base_token_program"], acc["base_mint"]), acc["base_mint"],
                                 acc["base_token_program"])]
    rest = [ix for ix in ixs[head_n:] if ix != pre[0]]  # the pool buy's own create of the same ATA (bytes)
    if init_uva:
        pre.append(init_uva_ix(builder.me))
    return ixs[:head_n] + pre + [cb] + rest


def crank_buy_ixs(builder, acc, st, lamports, min_out, micro, cu, tip=None):
    """[advance nonce?] + budget + [tip] + MigrateV2 + creation_probe's buy (ATAs, wrap, swap, unwrap).
    Without a nonce on the builder the advance is left out (dry runs / simulation)."""
    ixs = []
    if builder.nonce_pub:
        ixs.append(builder.advance_ix())
    ixs += builder.budget(micro, cu)
    if tip:
        ixs.append(builder.tip_ix(tip[0], tip[1]))
    ixs.append(migrate_ix(acc))
    saved = builder.nonce_pub
    builder.nonce_pub = builder.nonce_pub or builder.me  # buy_ixs always starts with an advance; strip it below
    try:
        buy = builder.buy_ixs(st, lamports, min_out, micro)
    finally:
        builder.nonce_pub = saved
    return ixs + buy[3:]  # drop buy's advance + its 2 budget ixs (ours come first)


def bundle_ixs(builder, acc, st, lamports, min_out, micro, cu_crank, cu_buy, tip=None, complete=None, pool_buy=True):
    """12-17 Jito BUNDLE split (box sim: one tx hit MaxInstructionTraceLengthExceeded at the pool buy; MigrateV2's
    CPIs + our buy are over Solana's 64-entry instruction trace per tx). Jerome: race = 2 txs, complete = 3 txs in
    ONE Jito bundle, which is atomic and ordered, so it keeps all-or-nothing:
      [complete only] curve tx: budget + our token ATA (idempotent) + [init_user_volume_accumulator] + curve buy
      crank tx:  budget + MigrateV2
      buy tx:    budget + pool buy (WSOL ATA, token ATA, wrap, swap, unwrap) + Jito tip (last, so paid only with all)
    No nonce (bundle txs sign on a recent blockhash). complete = dict(creator, fee_recipient, amount, max_cost,
    init_uva, cu). Returns a list of instruction lists in bundle order.
    12-17 Jerome ('instead of the 5 SOL after the migration, use it to complete the graduation'): complete with
    pool_buy=False = [curve tx, crank tx + Jito tip]; our bag is the curve tokens."""
    out = []
    if complete:
        if complete.get("buyback_recipient"):
            cb = curve_buy_v2_ix(acc["base_mint"], builder.me, complete["creator"], complete["fee_recipient"],
                                 complete["buyback_recipient"], complete["amount"], complete["max_cost"],
                                 base_prog=acc["base_token_program"])
        else:
            cb = curve_buy_ix(acc["base_mint"], builder.me, complete["creator"], complete["fee_recipient"],
                              complete["amount"], complete["max_cost"], base_prog=acc["base_token_program"])
        pre = [builder.create_ata_ix(cp.ata(builder.me, acc["base_token_program"], acc["base_mint"]),
                                     acc["base_mint"], acc["base_token_program"])]
        if complete.get("init_uva"):
            pre.append(init_uva_ix(builder.me))
        out.append(builder.budget(micro, complete.get("cu", 200_000)) + pre + [cb])
    out.append(builder.budget(micro, cu_crank) + [migrate_ix(acc)])
    if complete and not pool_buy:
        if tip:
            out[-1].append(builder.tip_ix(tip[0], tip[1]))
        return out
    saved = builder.nonce_pub
    builder.nonce_pub = builder.nonce_pub or builder.me  # buy_ixs always starts with an advance; strip it below
    try:
        buy = builder.buy_ixs(st, lamports, min_out, micro)
    finally:
        builder.nonce_pub = saved
    tx = builder.budget(micro, cu_buy) + buy[3:]
    if tip:
        tx.append(builder.tip_ix(tip[0], tip[1]))
    out.append(tx)
    return out


def alt_static(glob: dict, withdraw_authority: str, me: str, tips=(), extra=()) -> list:
    """Accounts for the box's address lookup table: everything in the crank+buy tx that is not a mint/pool account
    and not an invoked program id (invoked programs must stay static keys). Same for every graduation."""
    out = [TOKEN_2022, RENT, RECENT_BLOCKHASHES, pump_global(), withdraw_authority, cp.pda([b"__event_authority"], PUMP),
           cp.EVENT_AUTHORITY, cp.GLOBAL_CONFIG, WSOL, cp.FEE_CONFIG, cp.FEE_PROGRAM, cp.GLOBAL_VOLUME,
           cp.pda([b"user_volume_accumulator", cp.key(me)], PUMP_AMM), cp.ata(me, TOKEN, WSOL),
           # completing curve buy (pump side)
           cp.pda([b"global_volume_accumulator"], PUMP), cp.pda([b"user_volume_accumulator", cp.key(me)], PUMP),
           cp.pda([b"fee_config", cp.key(PUMP)], cp.FEE_PROGRAM)] + list(extra)
    for r in list(glob.get("protocol_recipients") or []) + list(glob.get("buyback_recipients") or []):
        out += [r, cp.ata(r, TOKEN, WSOL)]
    out += list(tips)
    seen, uniq = set(), []
    for a in out:
        if a and a not in seen:
            seen.add(a)
            uniq.append(a)
    return uniq


def tip_only_ixs(builder, tip, micro=1, cu=1_000):
    """Jito route: the tip rides in its OWN bundle tx (after the crank tx), so the crank tx carries no tip and no
    nonce (bundle = recent blockhash) and saves the bytes. Bundles are all-or-nothing, so the tip is paid only when
    the crank tx lands."""
    return builder.budget(micro, cu) + [builder.tip_ix(tip[0], tip[1])]


def static_not_in_alt(kp, ixs, alt_addrs, names=None):
    """(size, [(name, key)]) of the static keys a compiled tx carries that are not in the lookup table."""
    from solders.hash import Hash
    from solders.message import MessageV0
    alt = lookup_table(SYSTEM, list(alt_addrs))
    msg = MessageV0.try_compile(kp.pubkey(), ixs, [alt], Hash.from_string(SYSTEM))
    size = compile_tx(kp, ixs, SYSTEM, [alt])[2]
    names = names or {}
    inalt = set(alt_addrs)
    return size, [(names.get(str(k), "?"), str(k)) for k in msg.account_keys if str(k) not in inalt]


def key_names(acc: dict, st: dict, extra: dict | None = None) -> dict:
    """key -> readable name for the size report."""
    out = {}
    for k, v in acc.items():
        if isinstance(v, str):
            out.setdefault(v, k)
    for k, v in (st.get("pool") or {}).items():
        if isinstance(v, str):
            out.setdefault(v, "pool." + k)
    if isinstance(st.get("addr"), str):
        out.setdefault(st["addr"], "pool")
    out.update({SYSTEM: "system", RECENT_BLOCKHASHES: "sysvar_recent_blockhashes", PUMP: "pump",
                PUMP_AMM: "pump_amm", TOKEN: "token", TOKEN_2022: "token_2022", RENT: "rent", WSOL: "wsol",
                "ComputeBudget111111111111111111111111111111": "compute_budget",
                "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL": "ata_program"})
    pool = st.get("pool") or {}
    me, mint = acc.get("user"), acc.get("base_mint")
    if me and mint:
        out[cp.ata(me, st.get("token_prog") or TOKEN, mint)] = "my_token_ata"
        out[cp.ata(me, TOKEN, WSOL)] = "my_wsol_ata"
    if pool.get("coin_creator"):
        ca = cp.pda([b"creator_vault", cp.key(pool["coin_creator"])], PUMP_AMM)
        out[ca] = "amm_creator_vault_auth"
        out[cp.ata(ca, TOKEN, WSOL)] = "amm_creator_vault_ata"
        out[cp.pda([b"creator-vault", cp.key(pool["coin_creator"])], PUMP)] = "curve_creator_vault"
    if mint:
        out[cp.pda([b"pool-v2", cp.key(mint)], PUMP_AMM)] = "pool_v2"
    out.update(extra or {})
    return out


def lookup_table(table_addr: str, addresses: list):
    from solders.address_lookup_table_account import AddressLookupTableAccount
    from solders.pubkey import Pubkey
    return AddressLookupTableAccount(Pubkey.from_string(table_addr), [Pubkey.from_string(a) for a in addresses])


_TIP_SET = None
_STRIPPED = {}


def _tip_set():
    global _TIP_SET
    if _TIP_SET is None:
        try:
            import grad_probe as gp  # type: ignore
        except ImportError:  # pragma: no cover - repo
            from tradingbot import grad_probe as gp  # type: ignore
        _TIP_SET = set(cp.SENDER_TIPS) | set(gp.JITO_TIPS)
    return _TIP_SET


def strip_tips(alts):
    """12-17 box: Jito rejected every ride bundle 'Bundles must write lock at least one tip account': the block engine
    only reads the STATIC account keys, and our lookup table holds the tip accounts, so the compiler loaded the tip
    account from the table. Same table with every tip address swapped for an unused key (indexes unchanged), so tip
    accounts always compile as static keys (+32 B each)."""
    from solders.address_lookup_table_account import AddressLookupTableAccount
    from solders.pubkey import Pubkey
    tips, out = _tip_set(), []
    for a in alts or ():
        k = (str(a.key), len(a.addresses))
        if k not in _STRIPPED:
            addrs = [Pubkey.new_unique() if str(x) in tips else x for x in a.addresses]
            _STRIPPED[k] = AddressLookupTableAccount(a.key, addrs)
        out.append(_STRIPPED[k])
    return out


def compile_tx(kp, ixs, blockhash, alts=(), static_tips=False):
    """Versioned tx, optional address lookup tables (AddressLookupTableAccount list). Returns (b64, sig, size).
    static_tips: tip accounts are never loaded from a table (strip_tips; needed for any tx Jito must accept)."""
    from solders.hash import Hash
    from solders.message import MessageV0
    from solders.transaction import VersionedTransaction
    msg = MessageV0.try_compile(kp.pubkey(), ixs, strip_tips(alts) if static_tips else list(alts),
                                Hash.from_string(blockhash))
    tx = VersionedTransaction(msg, [kp])
    raw = bytes(tx)
    return base64.b64encode(raw).decode(), str(tx.signatures[0]), len(raw)


def unsigned_tx(payer, ixs, blockhash, alts=()):
    """Tx with a default (empty) signature, for simulateTransaction with sigVerify off."""
    from solders.hash import Hash
    from solders.message import MessageV0
    from solders.pubkey import Pubkey
    from solders.signature import Signature
    from solders.transaction import VersionedTransaction
    msg = MessageV0.try_compile(Pubkey.from_string(payer), ixs, list(alts), Hash.from_string(blockhash))
    tx = VersionedTransaction.populate(msg, [Signature.default()])
    return base64.b64encode(bytes(tx)).decode()


# -- box selftest -------------------------------------------------------------------------------------------------
def _accounts_of(tx):
    """Top-level pump migrate_v2 ix account list from a getTransaction json result (incl. loaded addresses)."""
    msg = tx["transaction"]["message"]
    keys = [a if isinstance(a, str) else a.get("pubkey") for a in msg["accountKeys"]]
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    keys += la.get("writable", []) + la.get("readonly", [])
    for ix in msg["instructions"]:
        if keys[ix["programIdIndex"]] != PUMP:
            continue
        data = _b58decode(ix["data"])
        if data[:8] == MIGRATE_V2:
            return [keys[i] for i in ix["accounts"]]
    return None


def _b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + cp.B58.index(ch)
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\0" * (len(s) - len(s.lstrip("1"))) + body


def compare(real: list, acc: dict) -> list:
    """Names whose derived address differs from the real tx (user excluded)."""
    bad = []
    for i, n in enumerate(NAMES + EXTRA_NAMES):
        if n == "user" or i >= len(real):
            continue
        if real[i] != acc[n]:
            bad.append((n, real[i], acc[n]))
    return bad


def _probe():
    try:
        import grad_probe as gp  # type: ignore
    except Exception:  # pragma: no cover
        from tradingbot import grad_probe as gp  # type: ignore
    return gp, gp._cli(start=False)


def _sigs_from_events(path, n=5):
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("kind") == "verify" and r.get("sig") and (r.get("cls") == "ok" or (not r.get("cls") and r.get("ok"))):
                    out.append(r["sig"])
    except OSError:
        pass
    return out[-n:]


def _kp(p):
    """The probe's signer (GradProbe keeps it on its builder, p.b.kp)."""
    kp = getattr(p, "kp", None) or getattr(getattr(p, "b", None), "kp", None)
    if kp is None:
        raise RuntimeError("probe has no keypair (expected p.b.kp)")
    return kp


def cmd_accounts(p, mint):
    g = parse_pump_global(p.account(pump_global()))
    acc = derive(mint, str(_kp(p).pubkey()), g["withdraw_authority"])
    print(json.dumps({"global": g, "accounts": acc}, indent=1))


def cmd_selftest(args):
    gp, p = _probe()
    me = str(_kp(p).pubkey())
    graw = p.account(pump_global())
    g = parse_pump_global(graw)
    print(f"pump global {pump_global()}: {g}")
    if not g:
        print("FAIL: pump global unreadable")
        return 1
    items = args or _sigs_from_events(os.path.join(HERE, "grad-events.jsonl"))
    if not items:
        print("no signatures given and no ok rows in grad-events.jsonl; pass a migrate_v2 SIG")
        return 1
    fails = 0
    last = None
    for it in items:
        tx = p.rpc("getTransaction", [it, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                           "commitment": "confirmed"}])
        if not tx:
            print(f"{it[:12]}: no transaction")
            continue
        real = _accounts_of(tx)
        if not real:
            print(f"{it[:12]}: no top-level migrate_v2 in the tx (old migrate or CPI)")
            continue
        mint = real[2]
        base_prog = real[19]
        acc = derive(mint, me, g["withdraw_authority"], base_prog=base_prog, quote_mint=real[3], quote_prog=real[20])
        bad = compare(real, acc)
        fails += bool(bad)
        print(f"{it[:12]} mint {mint[:8]} base_prog {base_prog[:6]}: " + ("ALL 26 MATCH" if not bad else
              "MISMATCH " + "; ".join(f"{n} real {r[:8]} ours {o[:8]}" for n, r, o in bad)))
        last = (mint, base_prog, acc)
    if not last:
        print("nothing compared")
        return 1
    # simulate crank + buy on the last (already migrated) mint: every account check must pass and the program must
    # refuse on state (curve already migrated / complete), not on seeds or ownership.
    mint, base_prog, acc = last
    cur = parse_curve(p.account(acc["bonding_curve"])) or {}
    glob = p.refresh_global(force=True)
    st = gp.state_for(event_for(acc), glob, cur.get("creator") or me, base_prog, 67.4e9, 2.069e14)
    b = cp.Builder(_kp(p), None)
    kp = _kp(p)
    tip = (cp.SENDER_TIPS[0], int(0.001 * 1e9))
    full = crank_buy_ixs(b, acc, st, int(0.01 * 1e9), 1, 1_000_000, 400_000, tip=tip)
    bh = p.latest_blockhash()
    raw_size = compile_tx(kp, full, bh)[2]
    fee_rec = g.get("fee_recipient") or me
    creator = cur.get("creator") or me
    alt_addrs = alt_static(glob, g["withdraw_authority"], me, cp.SENDER_TIPS, extra=[fee_rec])
    names = key_names(acc, st, {fee_rec: "pump_fee_recipient", creator: "curve_creator", me: "me (signer)",
                                cp.SYSTEM: "system / nonce placeholder"})
    b_n = cp.Builder(kp, cp.SYSTEM)  # nonce advance included (the address doesn't change the size)
    lam, cu = int(0.01 * 1e9), 400_000

    def _cb(bb, tp):
        return crank_buy_ixs(bb, acc, st, lam, 1, 1_000_000, cu, tip=tp)

    def _ccb(bb, tp):
        return complete_crank_buy_ixs(bb, acc, st, creator, fee_rec, 10 ** 12, 10 ** 9, lam, 1, 1_000_000, 500_000,
                                      tip=tp)
    # sender/staked = durable nonce + tip inside the tx; jito = recent blockhash, tip in its own bundle tx
    sizes = {}
    worst = None
    for label, fn in (("crank+buy", _cb), ("complete+crank+buy", _ccb)):
        for route, bb, tp in (("sender (nonce+tip)", b_n, tip), ("jito (no nonce, tip own tx)", b, None)):
            sz, miss = static_not_in_alt(kp, fn(bb, tp), alt_addrs, names)
            sizes[(label, route)] = sz
            print(f"{label:20s} {route:28s} {sz:5d} bytes -> {'fits' if sz <= TX_LIMIT else 'TOO BIG by %d' % (sz - TX_LIMIT)}")
            if worst is None or sz > worst[0]:
                worst = (sz, label, route, miss)
    print(f"crank+buy: {len(full)} ixs, {raw_size} bytes without a lookup table")
    print(f"static keys NOT in the lookup table ({worst[1]}, {worst[2]}; 32 bytes each):")
    for n, k in worst[3]:
        print(f"   {n:28s} {k}")
    alt_size = sizes[("crank+buy", "jito (no nonce, tip own tx)")]
    jito_ok = all(v <= TX_LIMIT for (lb, rt), v in sizes.items() if rt.startswith("jito"))
    # the full tx is too big to simulate without a real lookup table, so simulate MigrateV2 alone: every account
    # check must pass and the program must refuse on state (this mint is already migrated)
    # payer/user = a funded account (the grad wallet may be empty); sigVerify is off, so no signature is needed
    payer = os.environ.get("GRAD_SIM_PAYER") or g["withdraw_authority"]
    sim_acc = dict(acc, user=payer)
    b64 = unsigned_tx(payer, b.budget(1_000_000, 400_000) + [migrate_ix(sim_acc)], bh)
    print(f"simulating MigrateV2 alone with payer {payer[:8]}")
    sim = p.rpc("simulateTransaction", [b64, {"encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": True,
                                             "commitment": "processed"}])
    v = (sim or {}).get("value") or {}
    logs = v.get("logs") or []
    print("simulate err:", v.get("err"))
    for line in logs[:40]:
        print("  ", line[:160])
    text = " ".join(logs)
    # 12-16 box: pump logs "Bonding curve already migrated" and RETURNS SUCCESS (no-op), it doesn't error
    ok_state = any(w in text.lower() for w in ("bondingcurvealreadymigrated", "bondingcurvecomplete", "already in use",
                                                "alreadymigrated", "already migrated"))
    seeds = any(w in text for w in ("ConstraintSeeds", "ConstraintAddress", "AccountOwnedByWrongProgram",
                                     "InvalidAccountData", "ConstraintHasOne"))
    if ok_state and not v.get("err"):
        print("NOTE: MigrateV2 on an already-migrated curve is a NO-OP SUCCESS, so a crank+buy tx that loses the race "
              "still buys behind the winner; the armed mode's min_out must be set from the pre-big-buy pool price.")
    verdict = "PASS" if not fails and ok_state and not seeds and jito_ok else "CHECK"
    print(f"selftest {verdict}: derive mismatches {fails}, migrate state check {ok_state}, "
          f"account-constraint error {seeds}, jito sizes fit {jito_ok} (crank+buy {alt_size})")
    return 0 if verdict == "PASS" else 1


ALT_PROGRAM = "AddressLookupTab1e1111111111111111111111111"
ALT_FILE = os.environ.get("GRAD_ALT_FILE") or os.path.join(HERE, "grad_alt.json")
ALT_CHUNK = 20  # addresses per extend tx (20 x 32 bytes keeps the tx well under 1,232)


def alt_create_ix(authority: str, payer: str, recent_slot: int):
    """(table address, create ix) per the address-lookup-table program (no solders helper in our version)."""
    from solders.instruction import AccountMeta, Instruction
    from solders.pubkey import Pubkey
    P = Pubkey.from_string
    table, bump = Pubkey.find_program_address([cp.key(authority), int(recent_slot).to_bytes(8, "little")],
                                              P(ALT_PROGRAM))
    data = (0).to_bytes(4, "little") + int(recent_slot).to_bytes(8, "little") + bytes([bump])
    return str(table), Instruction(P(ALT_PROGRAM), data, [
        AccountMeta(table, False, True), AccountMeta(P(authority), True, False), AccountMeta(P(payer), True, True),
        AccountMeta(P(SYSTEM), False, False)])


def alt_extend_ix(table: str, authority: str, payer: str, addrs: list):
    from solders.instruction import AccountMeta, Instruction
    from solders.pubkey import Pubkey
    P = Pubkey.from_string
    data = (2).to_bytes(4, "little") + len(addrs).to_bytes(8, "little") + b"".join(cp.key(a) for a in addrs)
    return Instruction(P(ALT_PROGRAM), data, [
        AccountMeta(P(table), False, True), AccountMeta(P(authority), True, False), AccountMeta(P(payer), True, True),
        AccountMeta(P(SYSTEM), False, False)])


def parse_alt(raw: bytes) -> list:
    """Addresses held by a lookup table account (56-byte header, then 32 bytes each)."""
    if not raw or len(raw) < 56:
        return []
    return [cp.b58encode(raw[i:i + 32]) for i in range(56, len(raw) - 31, 32)]


def _alt_wanted(p):
    g = parse_pump_global(p.account(pump_global()))
    glob = p.refresh_global(force=True)
    me = str(_kp(p).pubkey())
    # 12-17: mayhem-mode coins pay the reserved fee recipients (pump curve buy: pump Global's; pool buy: pump_amm's +
    # their WSOL ATAs); without them in the table a mayhem complete tx is ~64 bytes over the limit.
    amm_res = parse_amm_reserved(p.account(cp.GLOBAL_CONFIG, "confirmed"))
    extra = [g["fee_recipient"]] + list(g.get("reserved_recipients") or [])
    for r in amm_res:
        extra += [r, cp.ata(r, TOKEN, WSOL)]
    try:
        import grad_probe as gp  # type: ignore
    except ImportError:  # pragma: no cover - repo
        from tradingbot import grad_probe as gp  # type: ignore
    # 12-17: Jito tip accounts too: the Jito route carries the complete tx without a nonce (boost extras made the
    # nonce version 1,242+ B), and a static tip account costs 32 bytes it doesn't have
    return alt_static(glob, g["withdraw_authority"], me, list(cp.SENDER_TIPS) + list(gp.JITO_TIPS), extra=extra)


def _real_wallet(p):
    """The ALT holds wallet-specific PDAs, so it must be built for the sniper wallet, never the dry ephemeral key."""
    import grad_probe as gp  # type: ignore
    path = os.environ.get("GRAD_KEY") or "/root/grad_key.json"
    if not os.path.exists(path):
        print("no sniper wallet at %s: run grad_probe.py keygen and fund it first" % path)
        return False
    if str(gp.load_keypair(path).pubkey()) != str(_kp(p).pubkey()):
        print("probe signer is not the wallet in %s" % path)
        return False
    return True


def _send_ixs(p, ixs, wait_s=60.0, sleep=time.sleep):
    """Blockhash + preflight at CONFIRMED (12-17: processed blockhash vs default finalized preflight failed the
    nonce create), then wait for confirmation so the next step sees the account. Returns (sig, size, status)."""
    bh = p.rpc("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]["blockhash"]
    b64, sig, size = compile_tx(_kp(p), ixs, bh)
    sig = p.rpc("sendTransaction", [b64, {"encoding": "base64", "preflightCommitment": "confirmed"}]) or sig
    t0 = time.time()
    while time.time() - t0 < wait_s:
        v = ((p.rpc("getSignatureStatuses", [[sig]]) or {}).get("value") or [None])[0]
        if v and v.get("confirmationStatus") in ("confirmed", "finalized"):
            return sig, size, ("FAILED %s" % (v["err"],) if v.get("err") else "confirmed")
        sleep(2)
    return sig, size, "not confirmed after %.0f s" % wait_s


def _alt_recent_slot(p):
    """A slot the lookup-table program accepts as recent: it must be in the SlotHashes sysvar of the bank that runs
    the tx, i.e. a real block BEFORE that bank (12-17: the finalized slot itself failed 'is not a recent slot' in
    a finalized-commitment simulation). Take the second-newest finalized block."""
    fin = p.rpc("getSlot", [{"commitment": "finalized"}])
    blocks = p.rpc("getBlocks", [fin - 40, fin, {"commitment": "finalized"}]) or []
    return blocks[-2] if len(blocks) >= 2 else fin - 8


def cmd_alt(args):
    """alt-show | alt-create [--send] | alt-extend [--send]. Real SOL only with --send AND CONFIRM=1."""
    gp, p = _probe()
    me = str(_kp(p).pubkey())
    want = _alt_wanted(p)
    have, table = [], None
    if os.path.exists(ALT_FILE):
        table = json.load(open(ALT_FILE)).get("table")
        have = parse_alt(p.account(table, "confirmed")) if table else []
    missing = [a for a in want if a not in set(have)]
    print(f"wallet {me}; table {table or 'none'} ({ALT_FILE}); holds {len(have)}, wanted {len(want)}, "
          f"missing {len(missing)}")
    cmd = args[0] if args else "alt-show"
    send = "--send" in args and os.environ.get("CONFIRM") == "1"
    if cmd == "alt-show":
        kpath = os.environ.get("GRAD_KEY") or "/root/grad_key.json"
        print("sniper wallet file %s: %s" % (kpath, "present" if os.path.exists(kpath) else
                                             "MISSING (wallet above is a throwaway dry key)"))
        for a in missing:
            print("   missing", a)
        return 0
    if not _real_wallet(p):
        return 1
    if cmd == "alt-create":
        if table and p.account(table, "confirmed") is not None:
            print("table already on chain (%s); use alt-extend (nothing done)" % ALT_FILE)
            return 1
        if table:
            print("recorded table %s has no account on chain (create never landed): making a new one" % table)
        slot = _alt_recent_slot(p)
        addr, ix = alt_create_ix(me, me, slot)
        rent = p.rpc("getMinimumBalanceForRentExemption", [56 + 32 * len(want)])
        print(f"create table {addr} (slot {slot}); rent for {len(want)} addresses ~{rent / 1e9:.5f} SOL "
              f"(refundable: deactivate + close later)")
        if not send:
            print("DRY: add --send with CONFIRM=1 to create it")
            return 0
        sig, size, st = _send_ixs(p, [ix])
        print(f"create tx {sig} ({size} B): {st}")
        if st != "confirmed":
            print("table not saved; rerun alt-create (it checks the chain first)")
            return 1
        tmp = ALT_FILE + ".tmp"
        json.dump({"table": addr, "authority": me, "slot": slot, "create_sig": sig}, open(tmp, "w"))
        os.replace(tmp, ALT_FILE)
        print(f"saved {ALT_FILE}. Next: grad_crank.py alt-extend --send")
        return 0
    if cmd == "alt-extend":
        if not table:
            print("no table yet: run alt-create first")
            return 1
        if not have and p.account(table, "confirmed") is None:
            print("table account not found on chain yet (create tx not landed?); retry in a few seconds")
            return 1
        if not missing:
            print("table complete, nothing to add")
            return 0
        for i in range(0, len(missing), ALT_CHUNK):
            chunk = missing[i:i + ALT_CHUNK]
            ix = alt_extend_ix(table, me, me, chunk)
            if not send:
                print(f"DRY: extend {len(chunk)} addresses ({compile_tx(_kp(p), [ix], p.latest_blockhash())[2]} B)")
                continue
            sig, size, st = _send_ixs(p, [ix])
            print(f"extend {len(chunk)} addresses tx {sig} ({size} B): {st}")
            if st != "confirmed":
                print("stopped; rerun alt-extend (it only adds what is still missing)")
                return 1
        if send:
            print("rerun grad_crank.py alt-show: expect 'missing 0' (new addresses are usable from the next slot)")
        return 0
    print(cmd_alt.__doc__)
    return 1


def oldest_sigs(rpc, addr, max_pages=20):
    """Page getSignaturesForAddress back (before cursor) to the address's real
    oldest signatures. Returns (sigs oldest first, total seen, reached_start).
    A busy pool has > 1000 sigs; one page never reaches its migration."""
    allp, before = [], None
    for _ in range(max_pages):
        opt = {"limit": 1000, "commitment": "confirmed"}
        if before:
            opt["before"] = before
        page = rpc("getSignaturesForAddress", [addr, opt]) or []
        allp += page
        if len(page) < 1000:
            return list(reversed(allp)), len(allp), True
        before = page[-1]["signature"]
    return list(reversed(allp)), len(allp), False


def _migrate_ix_accounts(tx):
    """Every pump migrate_v2 ix (top-level or inner/CPI) in a getTransaction json result -> account lists."""
    msg = tx["transaction"]["message"]
    keys = [a if isinstance(a, str) else a.get("pubkey") for a in msg["accountKeys"]]
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    keys += la.get("writable", []) + la.get("readonly", [])
    ixs = [("top", ix) for ix in msg["instructions"]]
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        ixs += [("inner", ix) for ix in inner.get("instructions") or []]
    out = []
    for where, ix in ixs:
        if keys[ix["programIdIndex"]] == PUMP and _b58decode(ix["data"])[:8] == MIGRATE_V2:
            out.append((where, [keys[i] for i in ix["accounts"]]))
    return out


MAYHEM_PROGRAM = "MAyhSmzXzV1pTf7LsNkrNwkWKTo4ougAJ1PPg47MD4e"  # pump-rust-client constants (12-17)
TOKEN_PROG = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN22_PROG = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PE9ZCwMwuVtYyN"
ATA_PROG = "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"
WIDE_SEEDS = [b"boost_vault", b"bonding-curve-v2", b"pool-v2", b"bonding-curve", b"pool-authority", b"sharing-config", b"mayhem-state",
              b"holder-rewards", b"global-params", b"sol-vault", b"creator-vault", b"creator_vault", b"metadata",
              b"user_volume_accumulator", b"global_volume_accumulator", b"fee_config", b"global", b"global_config",
              b"__event_authority", b"mint-authority", b"token-agent-payments", b"global-config", b"pool_lp_mint",
              b"bonding_curve_v2", b"pool_v2", b"cashback", b"buyback", b"quote-control"]


def tx_writable(tx, addr):
    """Is addr writable in this getTransaction json result (message header + loaded addresses)?"""
    msg = tx["transaction"]["message"]
    keys = [a if isinstance(a, str) else a.get("pubkey") for a in msg["accountKeys"]]
    la = (tx.get("meta") or {}).get("loadedAddresses") or {}
    if addr in la.get("writable", []):
        return True
    if addr in la.get("readonly", []) or addr not in keys:
        return False
    h = msg.get("header") or {}
    i, ns = keys.index(addr), h.get("numRequiredSignatures", 0)
    if i < ns:
        return i < ns - h.get("numReadonlySignedAccounts", 0)
    return i < len(keys) - h.get("numReadonlyUnsignedAccounts", 0)


def label_wide(real, creator=None):
    """Brute-force label for migrate_v2 extras: every seed in WIDE_SEEDS x (no key / each named account of the
    ix / creator) x (pump, pump_amm, fees, mayhem) programs, plus ATAs of every named account for both token
    programs over base / quote / lp mints. Seed list from pump-rust-client constants (12-17)."""
    k = cp.key
    names = dict(zip(NAMES, real))
    if creator:
        names["creator"] = creator
    progs = {"pump": PUMP, "amm": PUMP_AMM, "fees": cp.FEE_PROGRAM, "mayhem": MAYHEM_PROGRAM}
    out = {}
    for pn, prog in progs.items():
        for sd in WIDE_SEEDS:
            sn = sd.decode()
            out.setdefault(cp.pda([sd], prog), f"{pn} [{sn}]")
            for an, av in names.items():
                try:
                    out.setdefault(cp.pda([sd, k(av)], prog), f"{pn} [{sn}, {an}]")
                except Exception:
                    pass
    mints = {n: names[n] for n in ("base_mint", "quote_mint", "lp_mint") if names.get(n)}
    for an, av in names.items():
        for tn, tp in (("tok", TOKEN_PROG), ("tok22", TOKEN22_PROG)):
            for mn, mv in mints.items():
                try:
                    out.setdefault(cp.pda([k(av), k(tp), k(mv)], ATA_PROG), f"ATA({an}, {tn}, {mn})")
                except Exception:
                    pass
    sv = cp.pda([b"sol-vault"], MAYHEM_PROGRAM)
    for tn, tp in (("tok", TOKEN_PROG), ("tok22", TOKEN22_PROG)):
        for mn, mv in mints.items():
            out.setdefault(cp.pda([k(sv), k(tp), k(mv)], ATA_PROG), f"ATA(mayhem sol_vault, {tn}, {mn})")
    return out


def label_candidates(mint, creator=None):
    """Known PDAs a migrate_v2 remaining account could be (12-17: 6027 NotEnoughRemainingAccounts on our crank)."""
    k = cp.key
    c = {cp.pda([b"sharing-config", k(mint)], PUMP): "pump sharing_config(mint)",
         cp.pda([b"holder-rewards", k(mint)], PUMP): "pump holder_rewards(mint)",
         cp.pda([b"mayhem-state", k(mint)], PUMP): "pump mayhem_state(mint)",
         cp.pda([b"bonding-curve-v2", k(mint)], PUMP): "pump bonding-curve-v2(mint) (guessed seed)",
         cp.pda([b"bonding_curve_v2", k(mint)], PUMP): "pump bonding_curve_v2(mint) (guessed seed)",
         cp.pda([b"sharing-config", k(mint)], PUMP_AMM): "amm sharing_config(mint)",
         cp.pda([b"global-params"], PUMP): "pump global_params", cp.pda([b"sol-vault"], PUMP): "pump sol_vault",
         cp.pda([b"quote-control"], PUMP): "pump quote_control",
         cp.pda([b"global_volume_accumulator"], PUMP): "pump global_volume_accumulator",
         cp.pda([b"global_volume_accumulator"], PUMP_AMM): "amm global_volume_accumulator",
         cp.pda([b"fee_config", k(PUMP)], cp.FEE_PROGRAM): "fees fee_config(pump)",
         cp.pda([b"fee_config", k(PUMP_AMM)], cp.FEE_PROGRAM): "fees fee_config(pump_amm)",
         cp.FEE_PROGRAM: "pump fees program", PUMP: "pump program", PUMP_AMM: "pump_amm program",
         cp.pda([b"__event_authority"], cp.FEE_PROGRAM): "fees event_authority"}
    if creator:
        c[cp.pda([b"creator-vault", k(creator)], PUMP)] = "pump creator_vault(curve creator)"
        c[cp.pda([b"creator_vault", k(creator)], PUMP_AMM)] = "amm coin_creator_vault_authority(creator)"
    return c


def cmd_migcheck(args):
    """migcheck [grad-arm.jsonl] [N] | migcheck SIG ...: the real migrate_v2 of the last N pools our arm saw:
    account count, our 27 derived vs real, and every EXTRA (remaining) account with a label, owner and size."""
    gp, p = _probe()
    me = str(_kp(p).pubkey())
    g = parse_pump_global(p.account(pump_global()))
    sigs, path, n = [], os.path.join(HERE, "grad-arm.jsonl"), 6
    for a in args:
        if a.endswith(".jsonl"):
            path = a
        elif a.isdigit():
            n = int(a)
        else:
            sigs.append(a)
    if not sigs:
        pools = []
        try:
            for line in open(path):
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("kind") == "garm" and r.get("pool") and r["pool"] not in pools:
                    pools.append(r["pool"])
        except OSError:
            print(f"cannot read {path}")
            return 1
        for pool in pools[-n:]:
            ss, total, full = oldest_sigs(p.rpc, pool)
            ok = [x["signature"] for x in ss if not x.get("err")][:3]
            print(f"pool {pool[:8]}: {total} sigs{'' if full else ' (page cap hit, NOT the real oldest)'}, checking oldest {len(ok)}")
            sigs += ok
    seen_counts = {}
    for sig in sigs:
        tx = p.rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 1,
                                            "commitment": "confirmed"}])
        if not tx:
            print(f"{sig[:12]}: no transaction")
            continue
        found = _migrate_ix_accounts(tx)
        if not found:
            continue
        for where, real in found:
            mint = real[2]
            seen_counts[len(real)] = seen_counts.get(len(real), 0) + 1
            acc = derive(mint, me, g["withdraw_authority"], base_prog=real[19], quote_mint=real[3], quote_prog=real[20])
            bad = compare(real, acc)
            curve = parse_curve(p.account(acc["bonding_curve"], "confirmed")) or {}
            print(f"{sig[:12]} ({where}, err {bool((tx.get('meta') or {}).get('err'))}) mint {mint[:8]} accounts {len(real)} "
                  f"(named {len(NAMES)}) mayhem {curve.get('is_mayhem')} cashback {curve.get('is_cashback')}: "
                  + ("all MATCH (27 named + boost extras)" if not bad else "MISMATCH " + "; ".join(f"{a} real {r[:8]} ours {o[:8]}" for a, r, o in bad)))
            extra = real[len(NAMES):]
            if extra:
                labels = label_wide(real, curve.get("creator"))
                labels.update(label_candidates(mint, curve.get("creator")))
                info = (p.rpc("getMultipleAccounts", [extra, {"encoding": "base64", "commitment": "confirmed",
                                                               "dataSlice": {"offset": 0, "length": 0}}]) or {}).get("value") or []
                for i, (a, v) in enumerate(zip(extra, info + [None] * len(extra))):
                    print(f"   extra[{i}] {a} {labels.get(a, '?')} | {'W' if tx_writable(tx, a) else 'r'} "
                          f"| owner {(v or {}).get('owner', 'none')[:8]} "
                          f"lamports {(v or {}).get('lamports')}")
    print(f"migrate_v2 account counts seen: {seen_counts}")
    return 0


def main(argv=None):
    a = list(sys.argv[1:] if argv is None else argv)
    if not a:
        print(__doc__)
        return 0
    if a[0] == "selftest":
        return cmd_selftest(a[1:])
    if a[0] == "migcheck":
        return cmd_migcheck(a[1:])
    if a[0] in ("alt-show", "alt-create", "alt-extend"):
        return cmd_alt(a)
    if a[0] == "accounts" and len(a) > 1:
        _, p = _probe()
        return cmd_accounts(p, a[1]) or 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
