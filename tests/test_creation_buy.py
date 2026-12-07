import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "creationbuy"))
import creation_buy as cb  # noqa: E402


def _rows():
    # [sec, slot, payer, tokD, solD, tokA, solA]
    r = [[0, 100, "cr", 1000.0, 30.0, 1000.0, 30.0]]                 # creation, price 0.03
    r.append([0, 100, "cr", -100.0, 3.333333, 900.0, 33.333333])     # creator bundle buy
    r.append([0, 100, "sn1", -50.0, 1.960784, 850.0, 35.294117])     # sniper in C
    r.append([0, 101, "sn2", -50.0, 2.205882, 800.0, 37.5])          # sniper in C+1
    r.append([1, 102, "sn3", 50.0, -2.205882, 850.0, 35.294118])     # sell in C+2
    return r


def test_rows_and_bundle():
    res = cb.pool_result({"txs": _rows(), "create_ts": 1.0})
    g, _ = res["rows"]["N best"]
    assert abs(g - (37.5 / 800 / 0.03 - 1)) < 1e-6                    # exit end of C+1
    g2, _ = res["rows"]["N bundle"]
    assert abs(g2 - ((37.5 / 800) / (33.333333 / 900) - 1)) < 1e-6
    g3, _ = res["rows"]["N+1"]
    assert abs(g3 - ((35.294118 / 850) / (35.294117 / 850) - 1)) < 1e-6
    b = res["bundle"]
    assert b["creator_buys_C"] == 1 and b["other_buys_C"] == 1
    assert b["snipe_n"] == [1, 1, 0] and b["first_other_swap"] == 0
    assert b["chain_ok"] == b["chain_n"] == 2


def test_pull_is_rug():
    r = _rows()
    r.insert(3, [0, 101, "cr", -800.0, -35.0, 50.0, 0.29])
    res = cb.pool_result({"txs": r})
    assert res["rows"]["N best"][0] == -1.0 and res["rows"]["N+1"][0] == -1.0


def test_no_creation_and_main(tmp_path, capsys):
    assert cb.pool_result({"txs": [[0, 5, "x", -1.0, 1.0, 9.0, 31.0]]}) == {"skip": "no creation tx"}
    f = tmp_path / "f.jsonl"
    f.write_text(json.dumps({"pool": "P", "token_mint": "M", "create_ts": 1, "rec": {"txs": _rows()}}) + "\n")
    assert cb.main(["--flows", str(f)]) == 0
    out = capsys.readouterr().out
    assert "entry N best" in out and "sniper buys" in out


def test_filter_runs(tmp_path, capsys):
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "creationbuy"))
    import creation_filter as cf
    import random
    rnd = random.Random(1)
    f = tmp_path / "f.jsonl"
    with open(f, "w") as fh:
        for i in range(80):
            r = [list(x) for x in _rows()]
            k = rnd.uniform(0.9, 1.1)
            r[3][4] *= k
            r[3][6] = r[2][6] + r[3][4]
            fh.write(json.dumps({"pool": f"P{i}", "token_mint": "M", "create_ts": 1000 + i,
                                 "rec": {"txs": r}}) + "\n")
    assert cf.main(["--flows", str(f)]) == 0
    out = capsys.readouterr().out
    assert "oracle" in out and "VERDICT N bundle" in out and "VERDICT N+1" in out
    assert cf.main(["--flows", str(f), "--holds", "2,3,4"]) == 0
    out = capsys.readouterr().out
    assert "# HOLD 4" in out and "SUMMARY BY HOLD" in out and "strict 4-slot hold" in out
    assert cf.cb.HOLD == 2
