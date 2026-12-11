"""12-10: buy after a wash-bot sell leg (research/tenx/sellbuy.py)."""
import importlib.util
import json
import os

from tradingbot import flurry_study as fl
from tradingbot import wash_rhythm as wr
from tests.test_wash_rhythm import _wash_rec, _guard

_p = os.path.join(os.path.dirname(__file__), "..", "research", "tenx", "sellbuy.py")
_spec = importlib.util.spec_from_file_location("sellbuy", _p)
sb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sb)


def test_events_mark_wash_sells_causally():
    rec = _wash_rec()                                   # one bot: buy at 0, sell at 3, buy at 6 ...
    ser = _guard(lambda: wr.Series(fl.slot_flow(rec)))
    ev = _guard(lambda: sb.pool_events(ser, fl.slot_flow(rec), rec))
    kinds = {}
    for n, k, rel, a in ev:
        kinds.setdefault(k, set()).add(n)
    assert 3 in kinds["any sell"] and 9 in kinds["wash pair"]   # slot 0 has no prior price: not a leg
    assert 3 not in kinds.get("wallet sell", set())     # first sell: the bot had not sold before
    assert 9 in kinds["wallet sell"] and 15 in kinds["alt4 sell"]
    assert 0 not in kinds["any sell"]


def test_buy_after_sell_pays_on_a_wash_pool_and_main_reports(tmp_path):
    p = tmp_path / "flows.jsonl"
    p.write_text("".join(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": 1000.0 + i,
                                     "rec": _wash_rec(n_legs=60)}) + "\n" for i in range(12)))
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    text = sb.main(["--flows", str(p), "--holds", "5", "--min-n", "10", "--min-pools", "5"])
    assert (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES) == saved
    assert "PART 2  PASS" in text
    part2 = text.split("PART 2  PASS")[1]
    assert "wash pair" in part2 and "$" in part2


def test_pulled_ts_traps_and_end_of_record_drops():
    rec = _wash_rec(n_legs=20)
    ser = _guard(lambda: wr.Series(fl.slot_flow(rec)))
    assert _guard(lambda: sb.trade(ser, 9, 5, 0.01, 12)) == (-1.0, None)
    assert _guard(lambda: sb.trade(ser, ser.s[-1], 5, 0.01, None)) is None
    r = _guard(lambda: sb.trade(ser, 9, 5, 0.01, None))
    assert r is not None and r[0] > 0
    # SOL P&L: fixed cost is charged and a trap loses the stake
    assert abs(sb.sized_sol(-1.0, None, 100.0, 0.01, 0.01, 0.0025) - (-1.0025)) < 1e-9


def test_outflow_sizes_follow_the_dip_and_cap(tmp_path):
    # 12-11 (Jerome): size as a share of the SOL the dip took out, capped at a pool fraction
    assert sb.parse_sizes("0.01,out0.10c0.01")[1] == ("10%out<=1%", "out", 0.10, 0.01)
    rec = _wash_rec()
    ser = _guard(lambda: wr.Series(fl.slot_flow(rec)))
    sells = [n for n, k, _, _ in _guard(lambda: sb.pool_events(ser, fl.slot_flow(rec), rec)) if k == "any sell"]
    n = sells[0]
    sol = ser.sol_at(n)
    i = ser._i(n)
    out = ser.sol[i - 1] - sol
    assert out > 0
    big, small = ("x", "out", 1.0, 0.5), ("x", "out", 0.10, 0.5)
    assert abs(sb.size_frac(small, ser, n, sol) - 0.10 * out / sol) < 1e-12
    assert sb.size_frac(("x", "out", 1e6, 0.01), ser, n, sol) == 0.01          # capped
    assert sb.size_frac(big, ser, n, sol) <= 0.5
    p = tmp_path / "flows.jsonl"
    p.write_text("".join(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": 1000.0 + i,
                                     "rec": _wash_rec(n_legs=60)}) + "\n" for i in range(12)))
    text = sb.main(["--flows", str(p), "--holds", "5", "--min-n", "10", "--min-pools", "5",
                    "--fracs", "0.01,out0.10c0.01"])
    assert "10%out<=1% (~" in text and "| 1% (~" in text
