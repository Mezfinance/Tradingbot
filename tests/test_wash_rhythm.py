"""12-04: wash-bot rhythm study (detection vs shuffle, causal rules, per-swap wallets)."""
import json
import random

from tradingbot import flurry_study as fl
from tradingbot import wash_rhythm as wr


def _wash_rec(period=3, n_legs=40, size=2.0, sol=100.0, tok=1e6, payer="bot", noise_seed=None):
    """A constant-product pool where one bot buys `size` SOL then sells the same tokens back every `period`
    slots (B S B S ...). With noise_seed, sides and gaps are random instead."""
    rng = random.Random(noise_seed)
    rows, slot, held = [], 0, 0.0
    for i in range(n_legs):
        buy = (i % 2 == 0) if noise_seed is None else rng.random() < 0.5
        if buy:
            k = sol * tok
            new_sol = sol + size
            dtok = tok - k / new_sol
            sol, tok, held = new_sol, k / new_sol, held + dtok
            rows.append([0.0, slot, payer, -dtok, size, tok, sol])
        else:
            k = sol * tok
            q = held if held > 0 else 2000.0
            new_tok = tok + q
            dsol = sol - k / new_tok
            sol, tok, held = k / new_tok, new_tok, max(0.0, held - q)
            rows.append([0.0, slot, payer, q, -dsol, tok, sol])
        slot += period if noise_seed is None else rng.randint(1, 7)
    return {"create_ts": 1.0, "txs": rows}


def _guard(fn):
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, 20.0
        return fn()
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved


def test_detect_wash_beats_shuffle_and_noise_does_not():
    wash = _guard(lambda: wr.pool_stats(wr.Series(fl.slot_flow(_wash_rec())), "P"))
    noise = _guard(lambda: wr.pool_stats(wr.Series(fl.slot_flow(_wash_rec(noise_seed=7))), "Q"))
    assert wash["alternation"][0] == 1.0 and wash["alternation"][1] < 0.7
    assert wash["gap repeat"][0] == 1.0
    assert wash["pair match"][0] > 0.9
    assert abs(noise["alternation"][0] - noise["alternation"][1]) < 0.25


def test_clock_pair_fires_before_the_buy_leg_and_pays():
    rec = _wash_rec()
    ser = _guard(lambda: wr.Series(fl.slot_flow(rec)))
    fires = wr.pool_fires(ser, rec)
    # trades at 0,3,6,...; slot 0 is the first price (no leg), sells at 3, 9, 15, ...; clock pair decides 2 slots
    # after a sell once 4 legs (3, 6, 9, 12, 15 -> the sell at 15) are seen
    assert 15 + 2 in fires["clock pair"] and 15 + 2 in fires["clock pair g2-3"]
    assert 9 + 2 not in fires["clock pair"]                         # only 3 legs of history
    r, leg = _guard(lambda: ser.trade(17, 2, 0.01))
    assert ser.hit(17, 2) and r > 0.02 and leg is not None           # ~+4% buy leg minus 1%
    assert all(s % 6 == 3 for s in fires["ctrl sell"])
    assert "clock buys" not in fires


def test_swap_legs_and_wallets_only_on_real_sizes():
    rec = _wash_rec()
    legs = wr.swap_legs(rec)
    assert len(legs) == 40 and {lg[2] for lg in legs} == {1, -1}
    ws = wr.wallet_stats(legs)
    n, gcv, scv, alt = ws["bot"]
    assert n == 40 and gcv == 0.0 and alt == 1.0
    cap = {"create_ts": 1.0, "txs": [[0, s, "w%d" % (s % 2), -1e-9, 1e-9, 1e6, 100.0, True] for s in range(10)]
           + [[0, s, None, 1e-9, -1e-9, 1e6, 100.0, True] for s in range(10)]}
    assert wr.swap_legs(cap) == []
    assert wr.buyer_slots(cap)["w0"] == [0, 2, 4, 6, 8]


def test_wallet_clock_and_main(tmp_path):
    rec = _wash_rec()
    ser = _guard(lambda: wr.Series(fl.slot_flow(rec)))
    f = wr.pool_fires(ser, rec)
    assert 12 + 5 in f["wallet clock"]                               # buys every 6 slots: 0, 6, 12 -> 18, decide 17
    p = tmp_path / "flows.jsonl"
    p.write_text("".join(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": float(i),
                                     "rec": _wash_rec(noise_seed=i if i % 2 else None)}) + "\n" for i in range(4)))
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    text = wr.main(["--flows", str(p)])
    assert (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES) == saved
    assert "PART 1  DETECT" in text and "PART 2  TRADE" in text and "== hold 3 ==" in text
    assert "clock pair g2-3" in text and "payers with >= 4 legs" in text


def test_rug_guard_on_by_default_traps_and_skips():
    rec = _wash_rec()
    rows = rec["txs"]
    last = rows[-1]
    rows.append([0.0, last[1] + 1, "op", -1.0, -last[6] * 0.6, last[5] * 0.4, last[6] * 0.4])   # SOL falls to 40%
    ser = _guard(lambda: wr.Series(fl.slot_flow(rec)))
    assert _guard(lambda: ser.trade(last[1], 2, 0.01)) == (-1.0, None)          # trapped: -100%
    small = _guard(lambda: wr.Series(fl.slot_flow(_wash_rec(sol=10.0, size=0.2))))
    assert _guard(lambda: small.trade(20, 2, 0.01)) is None                     # under 20 SOL: skipped
    seen = {}
    orig = wr.run
    wr.run = lambda comb, holds, cost, files: seen.update(g=fl.PULL_GUARD, m=fl.MIN_SOL_RES) or []
    try:
        wr.main(["--flows", "/dev/null"])
    finally:
        wr.run = orig
    assert seen == {"g": True, "m": 20.0}


def test_size_mode_buckets_predicted_legs_and_prices_lp(tmp_path):
    rec = _wash_rec()                                   # 2 SOL legs on ~100 SOL: each up leg ~ +4%
    ser = _guard(lambda: wr.Series(fl.slot_flow(rec)))
    assert 0.03 < wr.predicted_impact(ser, 17) < 0.05
    assert 0.03 < wr.next_up_leg(ser, 17, 2) < 0.05 and wr.next_up_leg(ser, 18, 1) is None
    vol = wr.slot_volume(rec, fl.slot_flow(rec))
    assert abs(vol[0] - 2.0) < 1e-9
    r = _guard(lambda: wr.lp_trade(ser, vol, 75, 0.01, 0.002))
    ret, fee, trapped, n0 = r
    assert n0 == 0 and not trapped and 0 < fee < 0.01
    cap = {"create_ts": 1.0, "txs": [[0, s, "w", -1e-9, 1e-9, 1e6, 100.0, True] for s in range(5)]}
    assert wr.slot_volume(cap, fl.slot_flow(cap)) is None          # no amt, no per-swap sizes
    p = tmp_path / "flows.jsonl"
    p.write_text("".join(json.dumps({"pool": "P%d" % i, "token_mint": "M", "create_ts": 1.0,
                                     "rec": _wash_rec(n_legs=200)}) + "\n" for i in range(3)))
    text = wr.main(["--flows", str(p), "--size"])
    assert "SIZE (a)" in text and "SIZE (b)" in text and "2-5%" in text
    assert "fee yield to LPs" in text and "   450" in text


def test_drill_reports_concentration_seeds_and_rate(tmp_path):
    def pump(i):
        sol, tok, rows = 100.0, 1e6, []
        for k in range(20):
            k_ = sol * tok
            sol += 3.0
            dtok = tok - k_ / sol
            tok = k_ / sol
            rows.append([0.0, 2 * k, "b%d" % k, -dtok, 3.0, tok, sol])
        return {"create_ts": 1000.0 + 3600 * i, "txs": rows}
    p = tmp_path / "flows.jsonl"
    p.write_text("".join(json.dumps({"pool": "P%d" % i, "token_mint": "M", "create_ts": 1000.0 + 3600 * i,
                                     "rec": pump(i)}) + "\n" for i in range(4)))
    text = wr.main(["--flows", str(p), "--drill", "clock buys", "--drill-band", "0.05,inf"])
    assert "DRILL  rule 'clock buys', predicted leg 5-inf%" in text and "== hold 3: n" in text
    assert "ex-top3" in text and "seed halves" in text and "fires/day on the" in text and "segment(s)" in text and "by predicted gap: g2-3" in text
    assert "top pools by summed return" in text


def test_drill_by_week_and_fixed_sol(tmp_path):
    def pump(ts):
        sol, tok, rows = 100.0, 1e6, []
        for k in range(20):
            k_ = sol * tok
            sol += 3.0
            dtok = tok - k_ / sol
            tok = k_ / sol
            rows.append([0.0, 2 * k, "b%d" % k, -dtok, 3.0, tok, sol])
        return {"create_ts": ts, "txs": rows}
    ts = [1.7e9, 1.7e9 + 3600, 1.7e9 + 8 * 86400, 1.7e9 + 8 * 86400 + 60]
    p = tmp_path / "flows.jsonl"
    p.write_text("".join(json.dumps({"pool": "P%d" % i, "token_mint": "M", "create_ts": t, "rec": pump(t)}) + "\n"
                         for i, t in enumerate(ts)))
    text = wr.main(["--flows", str(p), "--drill", "clock buys", "--drill-band", "0.02,inf", "--fixed-sol", "0.15"])
    assert "by week of pool creation" in text and text.count("    2023-") + text.count("    2024-") >= 2
    assert "+ 0.15 SOL fixed per trade" in text
    g = [{"pool": "P", "ret": 0.05, "leg": (1.06, 100.0, 103.0), "sol": 100.0}]
    (r, q), = wr.fixed_cost_rets(g, 0.01, 0.01, 0.15)
    assert q < 1.0 * 0.05 and abs(q - r * 1.0) < 1e-9          # stake 1 SOL: fixed cost bites


def _buy_clock_rec(period=2, n=8, size=3.0, sol=100.0, tok=1e6):
    rows, slot = [], 0
    for _ in range(n):
        k = sol * tok
        new_sol = sol + size
        dtok = tok - k / new_sol
        sol, tok = new_sol, k / new_sol
        rows.append([0.0, slot, "bot", -dtok, size, tok, sol])
        slot += period
    return {"create_ts": 1.0, "txs": rows}


def test_short_clock_buys_fire_earlier_than_the_four_leg_rule():
    rec = _buy_clock_rec()
    ser = _guard(lambda: wr.Series(fl.slot_flow(rec)))
    fires = wr.pool_fires(ser, rec)
    # buys at 0,2,4,...; legs from slot 2; k legs seen at slot 2k -> decide at 2k + 1
    assert min(fires["clock buys 2"]) == 5 and min(fires["clock buys 3"]) == 7 and min(fires["clock buys"]) == 9
    assert fires["clock buys"] <= fires["clock buys 3"] <= fires["clock buys 2"]
    assert 5 in fires["clock buys 2 g2-3"]


def test_drill_runs_on_short_clock_rules(tmp_path):
    rec = _buy_clock_rec(n=20)
    p = tmp_path / "flows.jsonl"
    p.write_text(json.dumps({"pool": "P", "token_mint": "M", "create_ts": 1.7e9, "rec": rec}) + "\n")
    for rule in ("clock buys 2", "clock buys 3"):
        text = wr.main(["--flows", str(p), "--drill", rule, "--drill-band", "0.0,inf", "--fixed-sol", "0.0025"])
        assert f"DRILL  rule '{rule}'" in text and "== hold 3: n 0," not in text and "by predicted gap: g2-3" in text
