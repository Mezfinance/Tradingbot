"""Multi-symbol slots and real trade sizes in the discover/front-run study (owner, 12-01)."""
from tradingbot import flurry_study as fs
from tradingbot import frontrun_live as live
from tradingbot import precursor_gate as pg
from tradingbot.data import helius as he


def test_multi_symbol_keeps_every_flag_and_builds_motifs():
    assert fs.multi_symbol(5, 0, True, True, False, 3) == "FNO"          # single sym would be just "F"
    assert fs.multi_symbol(1, 2, False, False, True, 3) == "SB"
    assert fs.multi_symbol(1, 0, False, False, False, 3) == "b"
    assert fs.multi_symbol(0, 0, False, False, False, 3) == "."
    k = fs.multi_keys(".", "FN", "NO")
    assert k["mm2"] == "FN|NO" and k["mm3"] == ".|FN|NO" and k["N3"] == "011" and k["F3"] == "010"
    assert k["O3"] == "001" and k["S3"] == "000"


def _flow():
    slots = []
    for i, (b, s_, new) in enumerate([(4, 0, 2), (1, 2, 0), (3, 0, 1), (0, 1, 0), (2, 0, 2)]):
        slots.append({"slot": 100 + i, "n_buys": b, "buy_sol": 0.5 * b, "max_buy": 0.5 if b else 0.0,
                      "n_sells": s_, "sell_sol": 0.2 * s_, "net_sol": 0.5 * b - 0.2 * s_, "price": 1.0 + 0.1 * i,
                      "sol": 50.0 + i, "buyers": ["n%d_%d" % (i, j) for j in range(new)] + ["w"] * (b - new)})
    return {"slots": slots, "pull_slot": None}


def test_live_slotbank_matches_study_for_multisym_and_sizes():
    saved = fs.CAUSAL_WALLET
    fs.CAUSAL_WALLET = True
    try:
        want = fs._slot_bank(_flow(), 0.0, fs._tgt("price", 3, 1, 30.0))
    finally:
        fs.CAUSAL_WALLET = saved
    bank = live.SlotBank(flurry_min=3)
    for s, w in zip(_flow()["slots"], want):
        p = bank.peek(s)
        g = bank.push(s)
        assert p["mm3"] == g["mm3"]
        for k in fs.MULTI_KEYS:
            assert g[k] == w[k], k
        for k in ("buy_rel", "max_buy_rel", "sell_rel", "net_rel", "net_sellers"):
            assert abs(g["f"][k] - w["f"][k]) < 1e-12, k
    assert want[1]["f"]["buy_rel"] == 0.5 / 50.0                         # size over the reserve BEFORE the slot
    assert "net_rel" in fs.FRONT_MOVE_FIELDS                             # the net is the move: never a precursor


def test_gate_predicates_read_the_new_keys_by_name_and_meta():
    rec = {"f": {}, "sym": "F", "m2": ".F", "m3": "..F", **fs.multi_keys(".", "N", "FNO")}
    assert pg.predicate_from_name("set(N) = FNO")(rec)
    assert pg.predicate_from_name("sets N-1..N = N|FNO")(rec)
    assert pg.predicate_from_name("sets N-2..N = .|N|FNO")(rec)
    assert pg.predicate_from_name("N at N-2,N-1,N = 011")(rec)
    assert not pg.predicate_from_name("F at N-2,N-1,N = 011")(rec)
    assert pg.predicate_from_meta({"kind": "motif", "mkey": "mm2", "mot": "N|FNO"})(rec)


def test_merge_keeps_real_sizes_and_slot_flow_uses_them():
    pool, mint = "P", "Mxyz"

    def tx(slot, pre, post):
        return {"slot": slot, "blockTime": 100 + slot, "meta": {"err": None,
                "preTokenBalances": [{"owner": pool, "mint": mint, "uiTokenAmount": {"uiAmount": pre[0]}},
                                     {"owner": pool, "mint": he.SOL_MINT, "uiTokenAmount": {"uiAmount": pre[1]}}],
                "postTokenBalances": [{"owner": pool, "mint": mint, "uiTokenAmount": {"uiAmount": post[0]}},
                                      {"owner": pool, "mint": he.SOL_MINT, "uiTokenAmount": {"uiAmount": post[1]}}]}}
    txs = [tx(10, (100.0, 10.0), (90.0, 11.0)),          # buy 1.0 SOL
           tx(10, (90.0, 11.0), (80.0, 12.5)),           # buy 1.5 SOL (same slot)
           tx(11, (80.0, 12.5), (85.0, 11.7)),           # sell 0.8 SOL
           tx(12, (85.0, 11.7), (84.0, 11.9))]           # buy 0.2 SOL

    class _H:
        def history_window(self, p, a, b, c):
            return txs, True

    cap = [{"pool": pool, "token_mint": mint, "create_ts": 1.0,
            "slots": [[0, 10, 2, 0, ["a", "b"]], [1, 11, 0, 1, []], [2, 12, 1, 0, ["c"]]]}]
    rows, _ = fs.merge_capture_flows(cap, _H(), span_s=180, max_credits=1000)
    amt = rows[0]["rec"]["amt"]
    assert amt["10"] == [2.5, 0.0, 1.5] and amt["11"] == [0.0, 0.8, 0.0]
    flow = fs.slot_flow(rows[0]["rec"])
    s10 = next(s for s in flow["slots"] if s["slot"] == 10)
    assert s10["n_buys"] == 2 and abs(s10["buy_sol"] - 2.5) < 1e-9 and s10["max_buy"] == 1.5
    s11 = next(s for s in flow["slots"] if s["slot"] == 11)
    assert abs(s11["sell_sol"] - 0.8) < 1e-9 and abs(s11["net_sol"] + 0.8) < 1e-9
