"""ridehold.py: every-hold replay of the live ride trades (synthetic rows, no network)."""
import argparse
import importlib.util
import json
import os

import pytest

P = os.path.join(os.path.dirname(__file__), "..", "deploy", "box-patches", "ridehold.py")
spec = importlib.util.spec_from_file_location("ridehold", P)
rh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rh)

SLOT = 0.25


def args(d, **k):
    a = dict(dir=str(d), to=300.0, sl=30.0, sl_delay=2.0, lag=None, go=False, max_credits=5000, key_env="K_TEST")
    a.update(k)
    return argparse.Namespace(**a)


def trade(i, f, hold, exit_="hold_backstop", cost=2.0, after=True, end=None):
    """f(t) = bag value % vs cost. Path read every 0.25 s until `end`/hold; sell lands 2 slots later."""
    end = hold if end is None else end
    path = [[round(k * SLOT, 3), 1000 + k, round(f(k * SLOT), 2)] for k in range(int(end / SLOT) + 1)]
    ss = path[-1][1] + 2
    ts = end + 2 * SLOT
    ov = 0.003 + 1e-5
    net = cost * f(ts) / 100 - ov
    sig = "S%d" % i
    rows = [{"kind": "garm_trade", "ride": True, "t": 1.8e9 + i * 1000, "mint": "Mint%d" % i, "curve": "C%d" % i,
             "landed_sig": "L%d" % i, "tokens": 5, "cost_lam": int(cost * 1e9), "true_net_sol": net, "exit": exit_,
             "rem_sol": cost, "tp": {"path": path}, "sell": {"sell_sig": sig, "sell_slot": ss}}]
    h = {"kind": "garm_ride_hold", "v": 3, "sell_sig": sig, "sell_slot": ss, "sell_bt": 5000, "tips_sol": 0.003,
         "sold_sol": cost + net, "bag_gross_sol": cost * (1 + f(ts) / 100), "pool": "POOL", "count_complete": True,
         "hold": [{"d": d, "gain_sol": cost * (f(ts + d) - f(ts)) / 100, "txs_since": d * 10}
                  for d in (5, 15, 30, 60, 120, 300)]}
    return rows + ([h] if after else [])


def write(d, rows):
    with open(os.path.join(str(d), "grad-ride.jsonl"), "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")


def test_hold_values_match_the_true_path(tmp_path):
    write(tmp_path, trade(1, lambda t: t / 10, 60))
    a = args(tmp_path)
    t = rh.prep(a)[0][0]
    assert a.lag_used == pytest.approx(0.5)
    for T in (10, 30, 60, 120, 300):                       # before, at and long after our own sell
        v, how, _ = t.run(T, 30, 2, a.lag_used)
        assert how == "hold" and v == pytest.approx((T + 0.5) / 10 - t.ov, abs=0.06), T


def test_live_exit_reproduces_booked_net(tmp_path):
    write(tmp_path, trade(1, lambda t: t / 10, 60))
    a = args(tmp_path)
    t = rh.prep(a)[0][0]
    assert t.run(60, 30, 2, a.lag_used)[0] == pytest.approx(100 * t.r["true_net_sol"] / 2.0, abs=1e-6)


def test_stop_fires_only_from_delay_and_freezes_longer_holds(tmp_path):
    f = lambda t: -40 if t < 1.5 else (10 if t < 20 else -50)  # noqa: E731
    write(tmp_path, trade(1, f, 60))
    a = args(tmp_path)
    t = rh.prep(a)[0][0]
    assert t.run(10, 30, 2, a.lag_used)[1] == "hold"
    for T in (30, 60, 300):
        v, how, at = t.run(T, 30, 2, a.lag_used)
        assert how == "sl" and at == pytest.approx(20) and v == pytest.approx(-50 - t.ov, abs=0.01)


def test_live_stop_on_last_read_uses_the_real_fill(tmp_path):
    f = lambda t: 5 if t < 30 else (-31 if t < 30.3 else -44)  # noqa: E731
    write(tmp_path, trade(1, f, 300, "sl", end=30))
    a = args(tmp_path)
    t = rh.prep(a)[0][0]
    assert t.run(300, 30, 2, a.lag_used) == (t.netp, "sl", 30.0)
    assert rh.need_fetch([t], a) == []                      # outcome known at every hold: nothing to buy


def test_nohold_dust_and_topup(tmp_path, capsys):
    rows = []
    for i in range(1, 7):
        rows += trade(i, lambda t, i=i: i * 2 - 5 + t / 60, 60)
    bad = trade(20, lambda t: 3, 60)
    bad[0]["true_net_sol"] += 3.0                            # wallet top-up booked as P&L
    rows += bad + trade(21, lambda t: 3, 60, cost=0.01)
    rows.append({"kind": "garm_trade", "ride": True, "t": 1.8e9, "mint": "Open", "landed_sig": "LO", "tokens": 5,
                 "cost_lam": 10 ** 9, "true_net_sol": -0.1, "exit": "curve_not_complete",
                 "sell": {"on_curve": True, "sell_sig": "x"}})
    rows.append({"kind": "garm_trade", "ride": True, "crew": True, "t": 1.8e9, "landed_sig": "LC", "tokens": 5})
    write(tmp_path, rows)
    a = args(tmp_path)
    rh.report(a)
    out = capsys.readouterr().out
    assert "9 (" in out and "7 with a hold, 1 never held" in out and "1 dust" in out
    assert "used the tx" in out and "ALL LANDED TRADES: n 8" in out
    assert (tmp_path / "ridehold-report.json").exists()


def test_fetch_finds_the_stop_the_coarse_points_miss(tmp_path, monkeypatch, capsys):
    # after our sell at 30.5 s the bag dips to -60% for 10 s between hold-after points, then recovers
    f = lambda t: -60 if 100 <= t < 110 else 10  # noqa: E731
    rows = trade(1, f, 30)
    cost, tok, boost, vault = 2.0, 1_000_000, 0, 85_000_000_000
    h = rows[1]
    gross = h["bag_gross_sol"] * 1e9
    b0 = int(tok * vault / gross - tok)                      # pool state at which the bag is worth our gross
    h.update(sold_tokens=tok, pool_paid_sol=gross / 1e9, boost_sol=0.0, val0_sol=rh.cp_out(tok, b0, vault) / 1e9)
    write(tmp_path, rows)
    a = args(tmp_path)
    t = rh.prep(a)[0][0]
    assert t.run(300, 30, 2, a.lag_used)[1] == "hold"        # coarse points miss it
    q = rh.need_fetch([t], a)
    assert len(q) == 1 and q[0][2]

    def tx(n):
        val = cost * (1 + f(30.5 + n * SLOT) / 100) * 1e9
        quote = val * (b0 + tok) / tok                       # undone state worth val
        bal = [{"owner": "POOL", "mint": "Mint1", "uiTokenAmount": {"amount": str(b0 + tok)}},
               {"owner": "POOL", "mint": rh.WSOL, "uiTokenAmount": {"amount": str(int(quote - gross))}}]
        return {"slot": h["sell_slot"] + n, "blockTime": int(5000 + n * SLOT), "meta": {"postTokenBalances": bal}}
    calls = []

    class Fake:
        def __init__(self, key, cap):
            self.credits = 0

        def __call__(self, m, p, cost=1):
            self.credits += cost
            calls.append(m)
            k = int(p[1].get("paginationToken") or 0)
            return {"data": [tx(n) for n in range(k + 1, k + 101)], "paginationToken": str(k + 100)}
    monkeypatch.setattr(rh, "RPC", Fake)
    monkeypatch.setenv("K_TEST", "k")
    rh.fetch(a)
    assert calls == []                                       # no --go: nothing spent
    rh.fetch(args(tmp_path, go=True))
    assert len(calls) == 3                                   # stopped paging right after the trip (~slot 278)
    t = rh.prep(a)[0][0]
    v, how, at = t.run(300, 30, 2, a.lag_used)
    assert how == "sl" and at == pytest.approx(100, abs=0.6) and v == pytest.approx(-60, abs=0.5)
    assert t.run(90, 30, 2, a.lag_used)[0] == pytest.approx(10, abs=0.5)
    assert rh.need_fetch([t], a) == []
    assert "k_test" not in capsys.readouterr().out.lower()


def blind(i, f, hold, mig=2000):
    """A trade that held `hold` s with no reads logged: only its sell and the migration slot are known."""
    rows = trade(i, f, hold)
    del rows[0]["tp"]
    ss = mig + int(hold / SLOT)
    rows[0]["sell"]["sell_slot"] = rows[1]["sell_slot"] = ss
    rows.append({"kind": "garm_ride_after", "sell_sig": "S%d" % i, "mig_slot": mig, "sell_slot": ss,
                 "sell_after_mig_slots": ss - mig})
    return rows


def test_early_fetch_prices_the_first_seconds(tmp_path, monkeypatch, capsys):
    cost, tok, vault = 2.0, 1_000_000, 85_000_000_000
    f1 = lambda t: 20 - 4 * t if t < 10 else -60  # noqa: E731    blind trade
    f2 = lambda t: -40 if t < 3 else 30           # noqa: E731    stopped live at 2 s, then recovered
    rows = blind(1, f1, 60) + trade(2, f2, 300, "sl", end=2) + trade(3, lambda t: 5, 60)
    rows.append({"kind": "garm_ride_after", "sell_sig": "S3", "mig_slot": 998, "sell_slot": rows[-2]["sell"]["sell_slot"]})
    pools = {}
    for r, n, f, slot_at_0 in ((rows[1], 1, f1, 2002), (rows[4], 2, f2, 1000)):
        gross = r["bag_gross_sol"] * 1e9
        b0 = int(tok * vault / gross - tok)
        r.update(pool="P%d" % n, sold_tokens=tok, pool_paid_sol=gross / 1e9, boost_sol=0.0,
                 val0_sol=rh.cp_out(tok, b0, vault) / 1e9)
        pools["P%d" % n] = (n, f, slot_at_0, gross, b0, r["sell_slot"])
    write(tmp_path, rows)
    a = args(tmp_path, early_to=5.0)
    tr = rh.prep(a)[0]
    assert a.see_slots == pytest.approx(2)
    assert [(t.mint, b) for t, b in rh.need_early(tr, a)] == [("Mint1", True), ("Mint2", False)]
    assert tr[0].run(2, 0, 0, a.lag_used) is None
    asked = []

    class Fake:
        def __init__(self, key, cap):
            self.credits = 0

        def __call__(self, m, p, cost_=1):
            assert m == "getTransactionsForAddress"
            self.credits += cost_
            n, f, s0, gross, b0, ss = pools[p[0]]
            w = p[1]["filters"]["slot"]
            asked.append((p[0], w["gte"], w["lt"]))
            out = []
            for sl in range(w["gte"], w["lt"]):
                val = cost * (1 + f((sl - s0) * SLOT) / 100) * 1e9
                quote = val * (b0 + tok) / tok
                sold = sl >= ss
                bal = [{"owner": p[0], "mint": "Mint%d" % n, "uiTokenAmount": {"amount": str(b0 + (tok if sold else 0))}},
                       {"owner": p[0], "mint": rh.WSOL,
                        "uiTokenAmount": {"amount": str(int(quote - (gross if sold else 0)))}}]
                out.append({"slot": sl, "meta": {"postTokenBalances": bal},
                            "transaction": {"signatures": ["S%d" % n if sl == ss else "x"]}})
            return {"data": out}
    monkeypatch.setattr(rh, "RPC", Fake)
    monkeypatch.setenv("K_TEST", "k")
    rh.early(a)
    assert asked == [] and "nothing spent" in capsys.readouterr().out
    a = args(tmp_path, early_to=5.0, go=True)
    rh.early(a)
    assert [x[0] for x in asked] == ["P1", "P2"] and asked[0][1] == 2000
    rh.early(a)
    assert len(asked) == 2                                   # saved pools are never bought twice
    tr = rh.prep(a)[0]
    for T in (1, 2, 5):
        assert tr[0].run(T, 0, 0, a.lag_used)[0] == pytest.approx(f1(T + 0.5), abs=1.2), T
    assert tr[0].run(20, 0, 0, a.lag_used) is None            # between the read's end and our sell: unknown
    assert tr[0].run(60, 0, 0, a.lag_used) is not None
    assert tr[1].run(1, 0, 0, a.lag_used)[0] == pytest.approx(-40, abs=0.5)
    assert tr[1].run(4, 0, 0, a.lag_used)[0] == pytest.approx(30, abs=0.8)
    assert tr[1].early_diff and max(abs(x) for x in tr[1].early_diff) < 0.5
    assert rh.need_early(tr, a) == []
