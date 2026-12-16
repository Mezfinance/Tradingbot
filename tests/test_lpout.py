import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "research", "handmade", "lpout.py")


def test_outside_lp_split(tmp_path):
    recs = [
        {"pool": "PA", "create_ts": 1000, "rec": {"txs": [[1000, 1, "C", 1e6, 10, 1e6, 10],
                                                          [1020, 3, "W", 1e5, 2, 1.1e6, 12],
                                                          [1100, 5, "C", -1e6, -12, 1e5, 0.5]]}},
        {"pool": "PB", "create_ts": 2000, "rec": {"txs": [[2000, 1, "D", 1e6, 10, 1e6, 10],
                                                          [2010, 2, "X", -1e4, 1, 9.9e5, 11]]}},
        {"pool": "PC", "create_ts": 3000, "rec": {"txs": [[3000, 1, "E", 1e6, 10, 1e6, 10],
                                                          [3010, 2, "E", 1e5, 1, 1.1e6, 11]]}},
    ]
    f = tmp_path / "f.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in recs) + "\n")
    out = tmp_path / "o.json"
    r = subprocess.run([sys.executable, SCRIPT, "--flows", str(f), "--out", str(out)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    g = json.load(open(out))
    assert g == {"outside LP": ["PA"], "creator adds only": ["PC"], "no add after creation": ["PB"]}
    assert "OUTSIDE LP pools: 1" in r.stdout
