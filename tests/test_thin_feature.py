"""Thin pools stay in the training set (owner, 2026-11-30): the merge keeps them by default and the gate sees a
causal thin-pool state (cum_swaps / traded_slots / thin_so_far) that the live SlotBank reproduces exactly."""
from tradingbot import flurry_study as fs
from tradingbot import frontrun_live as live


def _flow(counts):
    """counts: [(n_buys, n_sells)] per slot; flat price so only the count features vary."""
    return {"slots": [{"slot": 100 + i, "n_buys": b, "buy_sol": 0.1 * b, "max_buy": 0.1 if b else 0.0,
                       "n_sells": s, "sell_sol": 0.05 * s, "net_sol": 0.1 * b - 0.05 * s, "price": 1.0,
                       "buyers": ["w%d" % j for j in range(b)]} for i, (b, s) in enumerate(counts)],
            "pull_slot": None}


def test_thin_so_far_is_causal_and_clears_at_the_merge_thresholds():
    flow = _flow([(2, 0), (0, 0), (2, 1), (2, 1), (2, 1), (2, 0), (2, 0)])
    recs = fs._slot_bank(flow, 0.0, fs._tgt("price", 3, 1, 30.0))
    cum = [r["f"]["cum_swaps"] for r in recs]
    traded = [r["f"]["traded_slots"] for r in recs]
    assert cum == [2, 2, 5, 8, 11, 13, 15]
    assert traded == [1, 1, 2, 3, 4, 5, 6]                # the empty slot does not count as traded
    # thin until BOTH >= 6 traded slots and >= 12 swaps: only the last slot clears it
    assert [r["f"]["thin_so_far"] for r in recs] == [1, 1, 1, 1, 1, 1, 0]
    assert "thin_so_far" in fs.BOOL_FIELDS and {"cum_swaps", "traded_slots"} <= set(fs.NUMERIC_FIELDS)


def test_live_slotbank_matches_and_peek_does_not_commit():
    flow = _flow([(3, 1), (1, 0), (4, 2), (0, 1), (5, 0)])
    want = fs._slot_bank(flow, 0.0, fs._tgt("price", 3, 1, 30.0))
    bank = live.SlotBank(flurry_min=3)
    for s, w in zip(flow["slots"], want):
        p = bank.peek(s)
        assert p["f"]["cum_swaps"] == w["f"]["cum_swaps"]
        g = bank.push(s)
        for k in ("cum_swaps", "traded_slots", "thin_so_far"):
            assert g["f"][k] == w["f"][k], k
    assert (live.THIN_MIN_SLOTS, live.THIN_MIN_SWAPS) == (fs.THIN_MIN_SLOTS, fs.THIN_MIN_SWAPS)


def test_merge_keeps_thin_pools_by_default():
    pool, mint = "P", "Mxyz"
    cap = [{"pool": pool, "token_mint": mint, "create_ts": 1.0,
            "slots": [[0, 10, 1, 0, ["a"]], [1, 11, 1, 0, ["b"]], [2, 12, 0, 1, []]]}]   # 3 slots, 3 swaps

    def _tx(slot, toka, sola):
        return {"slot": slot, "blockTime": 100 + slot, "meta": {"err": None, "postTokenBalances": [
            {"owner": pool, "mint": mint, "uiTokenAmount": {"uiAmount": toka}},
            {"owner": pool, "mint": fs.he.SOL_MINT, "uiTokenAmount": {"uiAmount": sola}}]}}

    class _H:
        def history_window(self, p, from_ts, span, pages):
            return ([_tx(10, 95.0, 6.0), _tx(11, 90.0, 7.0), _tx(12, 95.0, 6.5)], True)

    rows, _ = fs.merge_capture_flows(cap, _H(), span_s=180, max_credits=10000)
    assert [r["pool"] for r in rows] == [pool]             # was dropped by the old 6-slot / 12-swap default
