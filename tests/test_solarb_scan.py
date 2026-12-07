import json
import importlib.util
import pathlib

spec = importlib.util.spec_from_file_location(
    "scan_blocks", pathlib.Path(__file__).resolve().parents[1] / "research/solarb/scan_blocks.py")
sb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sb)

SOL, USDC = sb.SOL, "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
TIP = sorted(sb.JITO_TIP)[0]
BOT, POOL1, POOL2 = "BotProg111", "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc", "PhoeNiXZ8ByJGLkxNfZRnkUfjvmuYqLR89jjFHGqdXY"


def tb(ix, owner, mint, amt, dec=6):
    return {"accountIndex": ix, "owner": owner, "mint": mint, "uiTokenAmount": {"amount": str(amt), "decimals": dec}}


def arb_tx(err=None, payer_usdc_end=100):
    keys = ["Payer", TIP, "v1", "v2", "v3", "v4", "payerUsdc", BOT, POOL1, POOL2, "ComputeBudget111111111111111111111111111111"]
    pre_tok = [tb(2, "P1", SOL, 1000, 9), tb(3, "P1", USDC, 1000), tb(4, "P2", SOL, 1000, 9),
               tb(5, "P2", USDC, 1000), tb(6, "Payer", USDC, 100)]
    post_tok = [tb(2, "P1", SOL, 1100, 9), tb(3, "P1", USDC, 900), tb(4, "P2", SOL, 950, 9),
                tb(5, "P2", USDC, 1100), tb(6, "Payer", USDC, payer_usdc_end)]
    return {"transaction": {"signatures": ["sig1"], "message": {"accountKeys": keys, "instructions": [
        {"programIdIndex": 10}, {"programIdIndex": 7}]}},
        "meta": {"err": err, "fee": 10000, "preBalances": [10**9, 0] + [0] * 9,
                 "postBalances": [10**9 + 50 - 10000 - 20000 + 2_000_000, 20000] + [0] * 9,
                 "preTokenBalances": pre_tok, "postTokenBalances": post_tok,
                 "innerInstructions": [{"index": 1, "instructions": [{"programIdIndex": 8}, {"programIdIndex": 9}]}],
                 "loadedAddresses": {"writable": [], "readonly": []}}}


def test_sol_arb_detected():
    kind, info = sb.classify(arb_tx())
    assert kind == "arb"
    assert info["asset"] == "SOL" and info["tip"] == 20000 and info["fee"] == 10000
    assert info["net_raw"] == 50 - 30000 + 2_000_000
    assert info["prog"] == BOT and info["legs"] == 2
    assert info["dex"] == ["Orca Whirlpool", "Phoenix"]


def test_two_assets_changed_is_not_arb():
    kind, _ = sb.classify(arb_tx(payer_usdc_end=150))
    assert kind == "other"  # payer gained SOL and USDC: not a closed cycle


def test_failed_and_summary(tmp_path):
    rec, arbs = sb.scan_block({"blockTime": 1000, "transactions": [arb_tx(), arb_tx(err={"x": 1})]}, 5)
    assert rec["n"] == {"arb": 1, "fail": 1} and rec["fail_prog"] == {BOT: 1}
    rec2, _ = sb.scan_block({"blockTime": 1400, "transactions": []}, 1005)
    p = tmp_path / "a.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in arbs + [rec, rec2]) + "\n")
    import io
    buf = io.StringIO()
    sb.summarize(str(p), 200.0, out=buf)
    out = buf.getvalue()
    assert "successful arbs 1" in out and "fail/success 1.0" in out


class FakeRpc:
    def __init__(self, replies):
        self.replies, self.calls, self.credits = list(replies), [], 0

    def call(self, method, params, tries=6):
        self.calls.append((method, params))
        self.credits += 1
        return self.replies.pop(0)


def test_fetch_block_uses_v1_and_returns_error():
    rpc = FakeRpc([{"error": {"code": -32015, "message": "Transaction version (1) is not supported"}}])
    block, err = sb.fetch_block(rpc, 10)
    assert block is None and err["code"] == -32015
    assert rpc.calls[0][1][1]["maxSupportedTransactionVersion"] == 1


def test_main_stops_on_repeated_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("HELIUS_API_KEY", "x")
    fake = FakeRpc([{"result": 1_000_000}] + [{"error": {"code": -32600, "message": "bad"}}] * 50)
    monkeypatch.setattr(sb, "Rpc", lambda url, cap: fake)
    rc = sb.main(["--blocks", "20", "--out", str(tmp_path / "o.jsonl"), "--sol-usd", "100", "--max-errors", "3"])
    assert rc == 1 and fake.credits == 1 + 3  # one getBlock per failing target, no slot-offset retries


def test_parse_error_is_counted_not_fatal():
    rec, arbs = sb.scan_block({"blockTime": 1, "transactions": [{"meta": {"err": None}, "transaction": {"message": {}}}]}, 1)
    assert rec["n"] == {"parse_err": 1} and arbs == []


def test_strict_filter_keeps_only_closed_stable_or_sol_cycles():
    good = {"asset": "SOL", "mints": ["SOL", "USDC"], "legs": 2}
    assert sb.is_strict(good)
    assert not sb.is_strict({"asset": "SOL", "mints": ["abc", "def"], "legs": 4})   # SOL pools never moved
    assert not sb.is_strict({"asset": "XYZ", "mints": ["XYZ", "SOL"], "legs": 2})   # unpriced asset
    assert not sb.is_strict({"asset": "USDC", "mints": ["USDC", "SOL"], "legs": 1})


def test_report_has_where_table(tmp_path):
    rec, arbs = sb.scan_block({"blockTime": 1000, "transactions": [arb_tx(), arb_tx()]}, 5)
    rec2, _ = sb.scan_block({"blockTime": 1400, "transactions": []}, 1005)
    p = tmp_path / "a.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in arbs + [rec, rec2]) + "\n")
    import io
    buf = io.StringIO()
    sb.summarize(str(p), 200.0, out=buf)
    out = buf.getvalue()
    assert "WHERE IT STILL SHOWS UP" in out and "Orca Whirlpool+Phoenix" in out
