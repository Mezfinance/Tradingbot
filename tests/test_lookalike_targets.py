"""12-07: look-alike wallet target picker (research/lookalike/targets.py) on synthetic pools."""
import importlib.util
import json
import os
import random

_P = os.path.join(os.path.dirname(__file__), "..", "research", "lookalike", "targets.py")
spec = importlib.util.spec_from_file_location("lookalike_targets", _P)
lt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lt)

B58 = lt.B58


def _addr(rng):
    return "".join(rng.choice(B58[1:]) for _ in range(44 if rng.random() < 0.5 else 43))


def test_prefix_prob_is_exact_and_first_char_skewed():
    # every 1-char prefix sums (with '1' = leading zero bytes, tiny) to ~1
    tot = sum(lt.prefix_prob(c) for c in B58[1:])
    assert abs(tot - 1.0) < 1e-9
    # 44-char addresses only start with 1..J, so '2' is far likelier than 'z'
    assert lt.prefix_prob("2") > 2.5 * lt.prefix_prob("z")
    p4 = lt.match_prob("2abcXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXwxyz")
    assert 1e-15 < p4 < 1e-12


def test_picks_the_operators_wash_wallet_and_writes_pairs(tmp_path):
    rng = random.Random(1)
    op, wash = _addr(rng), _addr(rng)
    lines = []
    for i in range(8):
        sol, tok = 50.0, 1e6
        rows = [[0.0, 1000 * i, op, 1e6, 50.0, tok, sol]]
        for k in range(1, 30):
            w = wash if k % 3 == 0 else ("out%d_%d" % (i, k))
            d = 0.5
            tok2 = sol * tok / (sol + d)
            rows.append([k * 0.4, 1000 * i + k, w, tok2 - tok, d, tok2, sol + d])
            sol, tok = sol + d, tok2
        # pull by the creator at the end: both vaults drained
        rows.append([13.0, 1000 * i + 40, op, -tok * 0.99, -sol * 0.99, tok * 0.01, sol * 0.01])
        rec = {"create_ts": 1.7e9 + 3600 * i, "creator": op, "txs": rows}
        lines.append(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": rec["create_ts"],
                                 "rec": rec}))
    f = tmp_path / "flows.jsonl"
    f.write_text("\n".join(lines) + "\n")
    out, pat = tmp_path / "t.json", tmp_path / "pairs.txt"
    assert lt.main(["--flows", str(f), "--out", str(out), "--patterns", str(pat), "--min-pools", "3"]) == 0
    got = json.loads(out.read_text())
    ws = {r["wallet"]: r for r in got}
    assert wash in ws and op in ws
    assert "creator" in ws[op]["role"] and "puller" in ws[op]["role"]
    assert ws[op]["pulled_in_window"] == 8 and ws[op]["pulled_after_outside_buy"] == 8
    assert not any(w.startswith("out") for w in ws)
    line = [x for x in pat.read_text().splitlines() if x.endswith(wash)][0]
    assert line.split() == [wash[:4], wash[-4:], wash]
