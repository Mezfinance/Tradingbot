"""Offline checks for deploy/box-patches/brokbuy.py: level logic, caps, sells, and a simulated armed run."""
import importlib.util, os, sys, types

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location("brokbuy", os.path.join(HERE, "..", "deploy", "box-patches", "brokbuy.py"))


def load(tmp_path):
    os.environ["BROK_STATE"] = str(tmp_path / "st.json")
    os.environ["BROK_LOG"] = str(tmp_path / "log.jsonl")
    m = importlib.util.module_from_spec(SPEC)
    SPEC.loader.exec_module(m)
    return m


def test_parse_and_orders(tmp_path):
    b = load(tmp_path)
    buys = b.parse_pairs("600k:100,340000:200,150k:400")
    assert buys[0] == (600000.0, 100.0)
    st = b.new_state()
    orders = b.buy_orders(st, buys, 250)          # cap 250: 100 + 150 (trimmed), third dropped
    assert [(o[1], o[2]) for o in orders] == [(600000.0, 100.0), (340000.0, 150.0)]
    st["levels"]["600000"] = {}
    assert [o[1] for o in b.buy_orders(st, buys, 1000)] == [340000.0, 150000.0]
    assert b.buy_fires(600000, 590000, 2.0) and not b.buy_fires(600000, 610000, 2.0)
    assert not b.buy_fires(600000, 500000, 9.0)   # impact guard


def test_sell_plan(tmp_path):
    b = load(tmp_path)
    st = b.new_state()
    st.update(tokens_bought=1000, entry_mc=500000.0, first_buy_ts=1)
    tps = [(2, 0.5), (3, 0.25)]
    assert b.sell_plan(st, tps, 0.5, 0, 10, 900000) is None
    assert b.sell_plan(st, tps, 0.5, 0, 10, 1000000) == ("tp2", 500)
    st["tps"]["2"] = "x"
    assert b.sell_plan(st, tps, 0.5, 0, 10, 1600000) == ("tp3", 250)
    assert b.sell_plan(st, tps, 0.5, 0, 10, 240000) == ("stop", 1000)
    st2 = b.new_state(); st2.update(tokens_bought=1000, entry_mc=500000.0, first_buy_ts=1)
    assert b.sell_plan(st2, tps, 0, 72, 72 * 3600 + 1, 600000) == ("time_stop", 500)
    assert b.insider_alerts({"a": 100, "b": 100}, {"a": 74, "b": 90}) == ["a"]


class FakeChain:
    supply, dec, me = 972194143.0, 6, "ME"

    def __init__(self):
        self.mc = 800000.0
        self.sol, self.tok, self.sent = 5.0, 0, []

    def sol_balance(self):
        return self.sol

    def balances(self, accts):
        return {a: 1000 for a in accts}

    def send(self, q):
        self.sent.append(q)
        return "sig%d" % len(self.sent), None

    def deltas(self, sig):
        q = self.sent[-1]
        if q["inputMint"] == "SOL":
            return -int(q["inAmount"]), int(q["outAmount"])
        return int(q["outAmount"]), -int(q["inAmount"])


def test_simulated_run(tmp_path, monkeypatch):
    b = load(tmp_path)
    ch = FakeChain()
    su = 130.0
    price = lambda: ch.mc / ch.supply            # USD per token

    def quote(inp, out, amount):
        if out == b.USDC:
            return {"outAmount": str(int(su * 1e6)), "inAmount": str(amount)}
        if inp == b.SOL:
            tok = amount / 1e9 * su / price() * 1e6
            return {"inputMint": "SOL", "inAmount": str(amount), "outAmount": str(int(tok)), "priceImpactPct": "0.01"}
        sol = amount / 1e6 * price() / su * 1e9
        return {"inputMint": "BROK", "inAmount": str(amount), "outAmount": str(int(sol)), "priceImpactPct": "0.01"}

    monkeypatch.setattr(b, "jup_quote", quote)
    st = b.new_state()
    buys, tps = [(600000.0, 100.0), (340000.0, 200.0)], [(2, 0.5)]
    # dry run at 800k: nothing; at 590k dry: no send
    b.tick(ch, st, buys, tps, 300, 0.5, 0, False, False)
    ch.mc = 590000.0
    b.tick(ch, st, buys, tps, 300, 0.5, 0, False, False)
    assert ch.sent == [] and st["levels"] == {}
    # armed: first level fills once, not twice
    b.tick(ch, st, buys, tps, 300, 0.5, 0, False, True)
    b.tick(ch, st, buys, tps, 300, 0.5, 0, False, True)
    assert list(st["levels"]) == ["600000"] and len(ch.sent) == 1
    assert abs(st["usd_spent"] - 100) < 1 and abs(st["entry_mc"] - 590000) / 590000 < 0.01
    # price doubles: half sold
    ch.mc = 1200000.0
    b.tick(ch, st, buys, tps, 300, 0.5, 0, False, True)
    assert "2" in st["tps"] and abs(b.held(st) - st["tokens_bought"] / 2) <= 1
    # crash below the stop: everything out, even if it bounces mid-exit
    ch.mc = 280000.0                              # (340k level left out here: it would buy the dip first)
    b.tick(ch, st, buys[:1], tps, 300, 0.5, 0, False, True)
    n = len(ch.sent)
    b.tick(ch, st, buys, tps, 300, 0.5, 0, False, True)   # no buys after an exit-all
    assert len(ch.sent) == n
    assert b.held(st) <= 1 and st["exit_all"] == "stop"
    # restart resumes from the state file
    st2 = b.load_state()
    assert st2["levels"].keys() == st["levels"].keys()
