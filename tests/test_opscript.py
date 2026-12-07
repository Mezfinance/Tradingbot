"""12-07: repeat-operator study (research/tenx/opscript.py) on synthetic pools."""
import importlib.util
import json
import os
import random

_P = os.path.join(os.path.dirname(__file__), "..", "research", "tenx", "opscript.py")
spec = importlib.util.spec_from_file_location("opscript", _P)
ops = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ops)


def _pool(seed, creator, script_off, ts, slot0):
    """Seed 100 SOL at slot0, random small trades, plus (if script_off) a 4 SOL buy at slot0 + script_off."""
    rng = random.Random(seed)
    sol, tok = 100.0, 1e6
    rows = [[0.0, slot0, creator, 1e6, 100.0, tok, sol]]
    for k in range(1, 120):
        slot = slot0 + k
        if script_off and k == script_off:
            d = 4.0
        elif rng.random() < 0.2:
            d = rng.choice([0.3, -0.3])
        else:
            continue
        kk = sol * tok
        sol2 = sol + d
        tok2 = kk / sol2
        rows.append([k * 0.4, slot, creator if d > 3 else "w%d" % rng.randint(0, 50), tok2 - tok, d, tok2, sol2])
        sol, tok = sol2, tok2
    return {"create_ts": ts, "creator": creator, "txs": rows}


def test_script_rule_finds_the_operators_fixed_slot_buy(tmp_path):
    lines = []
    for i in range(16):
        op = "OPA" if i % 2 == 0 else "OP%d" % i
        ts = 1.7e9 + 400 * i
        rec = _pool(i, op, 10 if op == "OPA" else 0, ts, 1000 * i)
        lines.append(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": ts, "rec": rec}))
    p = tmp_path / "flows.jsonl"
    p.write_text("\n".join(lines) + "\n")
    text = ops.main(["--flows", str(p), "--holds", "2,3"])
    assert "PART 1  LINKAGE" in text and "PART 2  STABILITY" in text and "PART 4  FEATURE SWEEP" in text
    line = next(l for l in text.splitlines() if l.strip().startswith("script 3/3") and "next up" in l)
    up = int(line.split("next up")[1].split("%")[0])
    assert up >= 70                                     # the operator's slot-10 buy comes back every time
    assert "ops    1" in line
