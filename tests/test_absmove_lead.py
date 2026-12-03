"""12-03: abs-move lead check (breadth, direction, entry lag) on a merged flows file."""
import json
from tradingbot import flurry_study as fl
from tradingbot import absmove_lead as al
from tests.test_flurry_study import _cre_front


def test_breadth_flags_one_pool_carrying_the_band():
    rows = [("A", "a", 3.0)] + [("B%d" % i, "b%d" % i, -0.01) for i in range(9)]
    b = al.breadth(rows)
    assert b["pools"] == 10 and b["top1_share"] == 100.0
    assert b["mean"] > 0 and b["ex_top1"] < 0 and b["median"] < 0


def test_main_reports_bands_directions_and_offsets(tmp_path):
    p = tmp_path / "flows.jsonl"
    p.write_text("".join(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": float(i),
                                     "rec": _cre_front(i)}) + "\n" for i in range(4)))
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    text = al.main(["--flows", str(p), "--holds", "1-2", "--min-sol-res", "20"])
    assert (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES) == saved       # globals restored
    assert "band 20-30%  UP" in text and "band 30-inf%  DOWN" in text
    assert "pull_guard ON" in text and "N+3   h2" in text
    up30 = text.split("band 30-inf%  UP")[1].split("==")[1]
    assert "in 4 pools" in "band 30-inf%  UP" + text.split("band 30-inf%  UP")[1].split("\n")[0]
