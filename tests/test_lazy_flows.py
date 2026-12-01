"""flows_from_file indexes a JSONL and parses each pool's rec on demand (12-01: holding every rec wedged Fly)."""
import json

from tradingbot import flurry_study as fs


def test_lazy_flows_matches_eager_read_and_skips_dupes_and_torn_tail(tmp_path):
    p = tmp_path / "f.jsonl"
    a = {"pool": "A", "token_mint": "Ma", "create_ts": 5.0, "rec": {"create_ts": 5.0, "txs": [[0, 1, None, 0, 0, 1, 1, True]]}}
    a2 = dict(a, rec={"create_ts": 5.0, "txs": []})                      # a later duplicate: first one wins
    c = {"pool": "C", "token_mint": "Mc", "create_ts": 7.0, "shred": [[1]], "confirmed": [[2]]}
    p.write_text("\n".join(json.dumps(x) for x in (a, a2, c)) + "\n\n" + '{"pool": "D", "tok')
    metas, have = fs.flows_from_file(str(p))
    assert [m["pool"] for m in metas] == ["A", "C"] and metas[0]["create_ts"] == 5.0
    assert isinstance(have, fs.LazyFlows) and len(have) == 2 and "A" in have and "D" not in have
    assert have["A"] == a["rec"] and have.get("A") == a["rec"] and have.get("Z") is None
    assert have["C"]["confirmed"] == [[2]] and have["C"]["frontier"] == []
    assert sorted(have) == ["A", "C"]


def test_json_list_still_loads(tmp_path):
    p = tmp_path / "f.json"
    p.write_text(json.dumps([{"pool": "A", "token_mint": "Ma", "rec": {"create_ts": 3.0, "txs": []}}]))
    metas, have = fs.flows_from_file(str(p))
    assert metas == [{"pool": "A", "token_mint": "Ma", "create_ts": 3.0}] and have["A"] == {"create_ts": 3.0, "txs": []}
