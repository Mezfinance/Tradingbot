import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tradingbot"))

import creation_probe as cp  # noqa: E402
import grad_crank as gc  # noqa: E402
import grad_probe as gp  # noqa: E402

MINT = "CzLSujWBLFsSjncfkh59rUFqvafWcY5tzedWJSuypump"
WA = "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg"


def _kp():
    from solders.keypair import Keypair
    return Keypair()


def test_known_pdas():
    acc = gc.derive(MINT, cp.SYSTEM, WA)
    assert acc["global"] == "4wTV1YmiEkRvAtNtsSGPtUrqRYQMe5SKy2uB4Jjaxnjf"
    assert acc["event_authority"] == "Ce6TQqeHC9p8KetsN6JsjHK7UTZk7nasjjnr7XxXp9F1"
    assert acc["amm_global_config"] == cp.GLOBAL_CONFIG
    assert acc["pump_amm_event_authority"] == cp.EVENT_AUTHORITY
    assert acc["bonding_curve"] == gp.curve_address(MINT)
    assert len(gc.NAMES) == 27 and set(gc.NAMES + gc.EXTRA_NAMES) == set(acc)


def test_migrate_ix_flags():
    acc = gc.derive(MINT, cp.SYSTEM, WA)
    ix = gc.migrate_ix(acc)
    assert bytes(ix.data) == gc.MIGRATE_V2
    signers = [m for m in ix.accounts if m.is_signer]
    assert len(signers) == 1 and str(signers[0].pubkey) == cp.SYSTEM
    assert sum(m.is_writable for m in ix.accounts) == len(gc.WRITABLE)


def test_compare_and_parse_real_shape():
    acc = gc.derive(MINT, cp.SYSTEM, WA)
    real = [acc[n] for n in gc.NAMES]
    real[gc.NAMES.index("user")] = "someone"
    assert gc.compare(real, acc) == []
    real[10] = "x"
    assert [b[0] for b in gc.compare(real, acc)] == ["pool"]
    keys = ["payer"] + [acc[n] for n in gc.NAMES]
    data = cp.b58encode(gc.MIGRATE_V2)
    tx = {"transaction": {"message": {"accountKeys": keys, "instructions": [
        {"programIdIndex": keys.index(gc.PUMP), "accounts": list(range(1, 28)), "data": data}]}}, "meta": {}}
    assert gc._accounts_of(tx) == [acc[n] for n in gc.NAMES]


def test_crank_buy_fits_with_lookup_table():
    kp = _kp()
    me = str(kp.pubkey())
    rec = [str(_kp().pubkey()) for _ in range(16)]
    glob = {"lp_bps": 20, "protocol_bps": 5, "creator_bps": 5, "protocol_recipients": rec[:8],
            "buyback_recipients": rec[8:], "disable": 0}
    acc = gc.derive(MINT, me, WA)
    st = gp.state_for(gc.event_for(acc), glob, cp.SYSTEM, cp.TOKEN, 67.4e9, 2.069e14)
    b = cp.Builder(kp, "11111111111111111111111111111113")
    ixs = gc.crank_buy_ixs(b, acc, st, 10 ** 7, 1, 10 ** 6, 400_000, tip=(cp.SENDER_TIPS[0], 10 ** 6))
    progs = [str(i.program_id) for i in ixs]
    assert progs.index(gc.PUMP) < progs.index(gc.PUMP_AMM)       # migrate before the buy
    assert progs.count("ComputeBudget111111111111111111111111111111") == 2
    no_alt = gc.compile_tx(kp, ixs, cp.SYSTEM)[2]
    alt = gc.lookup_table(cp.SYSTEM, gc.alt_static(glob, WA, me, cp.SENDER_TIPS))
    with_alt = gc.compile_tx(kp, ixs, cp.SYSTEM, [alt])[2]
    assert no_alt > gc.TX_LIMIT >= with_alt


def test_unsigned_tx_and_curve_parse():
    acc = gc.derive(MINT, cp.SYSTEM, WA)
    assert gc.unsigned_tx(WA, [gc.migrate_ix(dict(acc, user=WA))], cp.SYSTEM)
    raw = bytearray(151)
    raw[24:32] = (5).to_bytes(8, "little")
    raw[48] = 1
    c = gc.parse_curve(bytes(raw))
    assert c["real_token"] == 5 and c["complete"] and c["quote_mint"] == cp.WSOL
    g = bytearray(160)
    g[113:145] = cp.key(WA)
    g[145] = 1
    assert gc.parse_pump_global(bytes(g))["withdraw_authority"] == WA


def test_signer_from_real_gradprobe():
    # 12-16 box crash: selftest read p.kp, but GradProbe keeps the signer on p.b.kp
    kp = _kp()
    p = gp.GradProbe(kp, "http://x", [], os.devnull, log=lambda *a: None)
    assert gc._kp(p) is kp
    acc = gc.derive(MINT, str(gc._kp(p).pubkey()), WA)
    assert acc["user"] == str(kp.pubkey())
    assert "p.kp" not in open(gc.__file__).read()


def test_complete_crank_buy_one_tx_fits(monkeypatch):
    monkeypatch.setattr(gc, "EXTRA_NAMES", [])  # without the 12-17 boost extras; with them see test below
    # Jerome 12-16: completing curve buy + MigrateV2 + pool buy in ONE tx
    kp = _kp()
    me = str(kp.pubkey())
    rec = [str(_kp().pubkey()) for _ in range(16)]
    glob = {"lp_bps": 20, "protocol_bps": 5, "creator_bps": 5, "protocol_recipients": rec[:8],
            "buyback_recipients": rec[8:], "disable": 0}
    acc = gc.derive(MINT, me, WA)
    st = gp.state_for(gc.event_for(acc), glob, cp.SYSTEM, cp.TOKEN, 67.4e9, 2.069e14)
    creator, fr = str(_kp().pubkey()), str(_kp().pubkey())
    b = cp.Builder(kp, "11111111111111111111111111111113")
    ixs = gc.complete_crank_buy_ixs(b, acc, st, creator, fr, 10 ** 12, 10 ** 9, 10 ** 7, 1, 10 ** 6, 500_000,
                                    tip=(cp.SENDER_TIPS[0], 10 ** 6))
    progs = [str(i.program_id) for i in ixs]
    pump_ix = [i for i in ixs if str(i.program_id) == gc.PUMP]
    assert len(pump_ix) == 2 and bytes(pump_ix[0].data)[:8] == gc.PUMP_BUY and bytes(pump_ix[1].data)[:8] == gc.MIGRATE_V2
    assert progs.index(gc.PUMP) < progs.index(gc.PUMP_AMM)
    data = bytes(pump_ix[0].data)
    assert int.from_bytes(data[8:16], "little") == 10 ** 12 and data[-1] == 1  # partial_fill on
    alt = gc.lookup_table(cp.SYSTEM, gc.alt_static(glob, WA, me, cp.SENDER_TIPS, extra=[fr]))
    assert gc.compile_tx(kp, ixs, cp.SYSTEM, [alt])[2] <= gc.TX_LIMIT


def test_complete_cost():
    c = {"virtual_token": 300 * 10 ** 12, "virtual_quote": 110 * 10 ** 9, "real_token": 10 * 10 ** 12}
    r = gc.complete_cost(c)
    assert r["tokens"] == 10 * 10 ** 12
    assert abs(r["lamports"] - 110e9 * 10 / 290) < 2 and r["with_fee"] > r["lamports"]
    assert gc.complete_cost(dict(c, real_token=0))["lamports"] == 0


def test_route_sizes_and_alt_report():
    # 12-16 box: crank+buy was 1,238 bytes with nonce + tip; recent-blockhashes sysvar now in the ALT, and the
    # jito route sends no nonce and puts the tip in its own bundle tx
    kp = _kp()
    me = str(kp.pubkey())
    rec = [str(_kp().pubkey()) for _ in range(16)]
    glob = {"lp_bps": 20, "protocol_bps": 5, "creator_bps": 5, "protocol_recipients": rec[:8],
            "buyback_recipients": rec[8:], "disable": 0}
    acc = gc.derive(MINT, me, WA, base_prog=gc.TOKEN_2022)
    creator, fr = str(_kp().pubkey()), str(_kp().pubkey())
    st = gp.state_for(gc.event_for(acc), glob, creator, gc.TOKEN_2022, 67.4e9, 2.069e14)
    alt = gc.alt_static(glob, WA, me, cp.SENDER_TIPS, extra=[fr])
    assert gc.RECENT_BLOCKHASHES in alt
    names = gc.key_names(acc, st, {fr: "pump_fee_recipient"})
    bn, bj = cp.Builder(kp, "11111111111111111111111111111113"), cp.Builder(kp, None)
    tip = (cp.SENDER_TIPS[0], 10 ** 6)
    s_nonce, miss = gc.static_not_in_alt(kp, gc.crank_buy_ixs(bn, acc, st, 10 ** 7, 1, 10 ** 6, 400_000, tip=tip),
                                         alt, names)
    s_jito, _ = gc.static_not_in_alt(kp, gc.crank_buy_ixs(bj, acc, st, 10 ** 7, 1, 10 ** 6, 400_000), alt, names)
    assert s_jito < s_nonce <= gc.TX_LIMIT
    assert gc.RECENT_BLOCKHASHES not in [k for _, k in miss]
    c_jito, _ = gc.static_not_in_alt(kp, gc.complete_crank_buy_ixs(bj, acc, st, creator, fr, 10 ** 12, 10 ** 9,
                                                                   10 ** 7, 1, 10 ** 6, 500_000), alt, names)
    assert c_jito <= gc.TX_LIMIT
    t = gc.tip_only_ixs(bj, tip)
    assert len(t) == 3 and gc.compile_tx(kp, t, cp.SYSTEM)[2] < 400


def test_alt_ixs_and_parse():
    kp = _kp()
    me = str(kp.pubkey())
    table, ix = gc.alt_create_ix(me, me, 123456789)
    d = bytes(ix.data)
    assert d[:4] == b"\0\0\0\0" and int.from_bytes(d[4:12], "little") == 123456789 and len(d) == 13
    assert str(ix.accounts[0].pubkey) == table and ix.accounts[1].is_signer and ix.accounts[2].is_writable
    addrs = [str(_kp().pubkey()) for _ in range(gc.ALT_CHUNK)]
    ex = gc.alt_extend_ix(table, me, me, addrs)
    e = bytes(ex.data)
    assert e[:4] == (2).to_bytes(4, "little") and int.from_bytes(e[4:12], "little") == len(addrs)
    assert gc.compile_tx(kp, [ex], cp.SYSTEM)[2] <= gc.TX_LIMIT
    raw = bytes(56) + b"".join(cp.key(a) for a in addrs)
    assert gc.parse_alt(raw) == addrs and gc.parse_alt(b"") == []


def test_send_ixs_confirmed_and_recent_slot():
    from solders.keypair import Keypair
    from solders.system_program import TransferParams, transfer
    from tradingbot import grad_crank as gc
    calls = []

    class B:
        kp = Keypair()

    class P:
        b = B()

        def rpc(self, m, params):
            calls.append((m, params))
            if m == "getLatestBlockhash":
                return {"value": {"blockhash": "11111111111111111111111111111111"}}
            if m == "sendTransaction":
                return "SIG"
            if m == "getSignatureStatuses":
                return {"value": [{"confirmationStatus": "confirmed", "err": None}]}
            if m == "getSlot":
                return 1000
            if m == "getBlocks":
                return [990, 995, 999, 1000]
    p = P()
    ix = transfer(TransferParams(from_pubkey=p.b.kp.pubkey(), to_pubkey=Keypair().pubkey(), lamports=1))
    sig, size, st = gc._send_ixs(p, [ix], sleep=lambda s: None)
    assert (sig, st) == ("SIG", "confirmed") and size > 0
    d = dict((m, a) for m, a in calls)
    assert d["getLatestBlockhash"] == [{"commitment": "confirmed"}]
    assert d["sendTransaction"][1]["preflightCommitment"] == "confirmed"
    assert gc._alt_recent_slot(p) == 999          # a block before the finalized one, never the finalized slot


def test_migrate_ix_accounts_top_and_inner():
    from solders.keypair import Keypair
    keys = [str(Keypair().pubkey()) for _ in range(30)] + [gc.PUMP]
    data = gc.cp.b58encode(gc.MIGRATE_V2)
    ix = {"programIdIndex": 30, "data": data, "accounts": list(range(29))}
    tx = {"transaction": {"message": {"accountKeys": keys, "instructions": [ix]}},
          "meta": {"innerInstructions": [{"instructions": [dict(ix, accounts=list(range(27)))]}]}}
    got = gc._migrate_ix_accounts(tx)
    assert [(w, len(a)) for w, a in got] == [("top", 29), ("inner", 27)]
    mint = keys[2]
    assert len(gc.label_candidates(mint, keys[5])) >= 19


def test_oldest_sigs_pages_back():
    from tradingbot import grad_crank as gc
    data = [{"signature": f"s{i}"} for i in range(2500)]  # newest first
    calls = []

    def rpc(method, params):
        opt = params[1]
        calls.append(opt.get("before"))
        start = 0 if not opt.get("before") else int(opt["before"][1:]) + 1
        return data[start:start + opt["limit"]]

    sigs, total, full = gc.oldest_sigs(rpc, "X")
    assert full and total == 2500 and len(calls) == 3
    assert sigs[0]["signature"] == "s2499"
    sigs, total, full = gc.oldest_sigs(rpc, "X", max_pages=2)
    assert not full and total == 2000


def test_label_wide_finds_v2_pdas():
    from tradingbot import grad_crank as gc
    from tradingbot import creation_probe as cp
    from solders.pubkey import Pubkey
    real = [str(Pubkey.new_unique()) for _ in range(27)]
    mint = real[2]
    lab = gc.label_wide(real)
    assert lab[cp.pda([b"bonding-curve-v2", cp.key(mint)], gc.PUMP)] == "pump [bonding-curve-v2, base_mint]"
    assert lab[cp.pda([b"pool-v2", cp.key(mint)], gc.PUMP_AMM)] == "amm [pool-v2, base_mint]"


def test_tx_writable():
    from tradingbot import grad_crank as gc
    tx = {"transaction": {"message": {"accountKeys": ["P", "S2", "W", "R"],
                                      "header": {"numRequiredSignatures": 2, "numReadonlySignedAccounts": 1,
                                                 "numReadonlyUnsignedAccounts": 1}}},
          "meta": {"loadedAddresses": {"writable": ["LW"], "readonly": ["LR"]}}}
    assert [gc.tx_writable(tx, a) for a in ("P", "S2", "W", "R", "LW", "LR")] == [True, False, True, False, True, False]


def test_static_tips_never_loaded_from_table():
    """12-17 box: Jito rejects 'must write lock at least one tip account' when the tip account comes from the table."""
    import base64 as b64
    from solders.keypair import Keypair as K
    from solders.system_program import TransferParams, transfer
    from solders.pubkey import Pubkey
    from solders.transaction import VersionedTransaction
    kp = K()
    tip = gp.JITO_TIPS[0]
    other = str(K().pubkey())
    alt = gc.lookup_table(str(K().pubkey()), [tip, other])
    ix = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=Pubkey.from_string(tip), lamports=1000))
    ix2 = transfer(TransferParams(from_pubkey=kp.pubkey(), to_pubkey=Pubkey.from_string(other), lamports=1000))
    bh = str(K().pubkey())
    for static, want in ((False, False), (True, True)):
        raw, _, _ = gc.compile_tx(kp, [ix, ix2], bh, [alt], static_tips=static)
        keys = {str(k) for k in VersionedTransaction.from_bytes(b64.b64decode(raw)).message.account_keys}
        assert (tip in keys) is want and other not in keys
