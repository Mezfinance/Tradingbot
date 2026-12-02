"""localshred-merge streams the capture, writes each pool as it lands, and --resume skips pools already merged
(12-01: the all-in-memory merge wedged the 4 GB Fly machine and a restart lost every credit spent)."""
import json

from tradingbot import cli
from tradingbot import flurry_study as fs
from tradingbot.data import helius as he


def _cap(pool, mint, nslots):
    return {"pool": pool, "token_mint": mint, "create_ts": 1.0,
            "slots": [[i, 10 + i, 1, 0, ["w%d" % i]] for i in range(nslots)]}


def _tx(pool, mint, slot, toka, sola):
    return {"slot": slot, "blockTime": 100 + slot, "meta": {"err": None, "postTokenBalances": [
        {"owner": pool, "mint": mint, "uiTokenAmount": {"uiAmount": toka}},
        {"owner": pool, "mint": he.SOL_MINT, "uiTokenAmount": {"uiAmount": sola}}]}}


def test_load_capture_best_keeps_richest_and_skips_a_torn_tail(tmp_path):
    p = tmp_path / "cap.jsonl"
    p.write_text(json.dumps(_cap("A", "Ma", 3)) + "\n" + json.dumps(_cap("A", "Ma", 5)) + "\n"
                 + json.dumps(_cap("B", "Mb", 4)) + "\n" + '{"pool": "C", "slo')
    recs, n = fs.load_capture_best(str(p))
    assert n == 3 and sorted((r["pool"], len(r["slots"])) for r in recs) == [("A", 5), ("B", 4)]


def test_cli_merge_writes_as_it_goes_and_resume_skips_done_pools(tmp_path, monkeypatch):
    cap = tmp_path / "cap.jsonl"
    cap.write_text("\n".join(json.dumps(_cap(p, "M" + p, 4)) for p in ("A", "B", "C")) + "\n")
    out = tmp_path / "flows.jsonl"
    calls = []

    def fake_window(self, pool, from_ts, span, pages):
        calls.append(pool)
        m = "M" + pool
        return [_tx(pool, m, 10 + i, 100.0 - i, 5.0 + i) for i in range(4)], True

    monkeypatch.setattr(he.Helius, "history_window", fake_window)
    out.write_text(json.dumps({"pool": "A", "token_mint": "MA", "create_ts": 1.0, "rec": {"txs": []}}) + "\n"
                   + '{"pool": "B", "tok')                            # B's line was torn by a crash
    cli.main(["localshred-merge", "--capture", str(cap), "--out", str(out), "--resume", "--max-credits", "1000", "--min-cap-slots", "3", "--min-cap-swaps", "0"])
    assert sorted(calls) == ["B", "C"]                                # A not re-fetched
    pools = []
    for line in out.read_text().splitlines():
        try:
            pools.append(json.loads(line)["pool"])
        except ValueError:
            pass
    assert sorted(pools) == ["A", "B", "C"]
    calls.clear()
    cli.main(["localshred-merge", "--capture", str(cap), "--out", str(out), "--max-credits", "1000", "--min-cap-slots", "3", "--min-cap-swaps", "0"])
    assert sorted(calls) == ["A", "B", "C"]                           # no --resume: fresh overwrite
    assert len(out.read_text().splitlines()) == 3


def test_lazy_capture_reads_one_rec_at_a_time_and_feeds_the_merge(tmp_path):
    p = tmp_path / "cap.jsonl"
    p.write_text(json.dumps(_cap("A", "Ma", 3)) + "\n\n" + json.dumps(_cap("B", "Mb", 4)) + "\n"
                 + json.dumps(_cap("A", "Ma", 6)) + "\n")
    lc, n = fs.load_capture_best(str(p))
    assert isinstance(lc, fs.LazyCapture) and n == 3 and len(lc) == 2
    assert [(r["pool"], len(r["slots"])) for r in lc] == [("A", 6), ("B", 4)]
    assert [r["pool"] for r in lc] == ["A", "B"]                      # re-iterable
