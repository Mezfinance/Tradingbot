"""12-17 graduation ride sniper on the dashboard: boxgrad.ingest (rows split into trades / slim events), boxgrad.feed
(trade + ride_after + hold-after join, stats, days, skips), the /api/boxgrad/ingest route and the box shipper
deploy/box-patches/gradship.py end to end (incl. a log truncated in place)."""
import importlib.util
import json
import os
import urllib.request

from tradingbot import boxdip, boxgrad
from tradingbot import dashboard as dash
from tradingbot import health
from tradingbot.journal import Journal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
T0 = 1_797_550_000.0


def _rows():
    return [
        {"kind": "garm", "mode": "ride", "curve": "C1", "mint": "M1aaaaaaaa", "t": T0, "skip": "busy (a trade is open)",
         "sim": {"big": "x" * 500}},
        {"kind": "garm_trade", "ride": True, "mode": "ride", "curve": "C1", "mint": "M1aaaaaaaa", "t": T0 + 1,
         "curve_max_cost": 0.5, "tokens": 1000, "exit": "bot_migrated", "pool": "P1",
         "mig_seen": {"by": "shred", "s_after_land": 2.5}, "hold_s": 120,
         "sell": {"sell_sig": "S1", "sell_slot": 105, "sold_by": "fanout"}, "true_net_sol": 0.05,
         "variants": [{"sig": "B1"}]},
        {"kind": "garm_trade", "ride": True, "mode": "ride", "curve": "C2", "mint": "M2bbbbbbbb", "t": T0 + 50,
         "curve_max_cost": 0.2, "tokens": 0, "trade_counted": False, "true_net_sol": -0.0005,
         "variants": [{"sig": "B2"}]},
        {"kind": "garm_trade", "ride": True, "mode": "ride", "curve": "C3", "mint": "M3cccccccc", "t": T0 + 90000,
         "curve_max_cost": 1.0, "tokens": 5, "exit": "self_crank", "pool": "P3",
         "sell": {"sell_sig": "S3", "sell_slot": 900, "sold_by": "fanout"}, "true_net_sol": -0.02,
         "variants": [{"sig": "B3"}]},
        {"kind": "garm_ride_after", "curve": "C1", "sell_sig": "S1", "mig_slot": 103, "sell_after_mig_slots": 2,
         "big_buy_sol": 40.0},
        {"kind": "garm_ride_hold", "curve": "C1", "sell_sig": "S1", "v": 2,
         "hold": [{"d": 60, "vs_sold_pct": 99.0}]},                                 # old version: ignored
        {"kind": "garm_ride_hold", "curve": "C1", "sell_sig": "S1", "v": 3, "true_net_sol": 0.05,
         "hold": [{"d": 60, "vs_sold_pct": 20.0, "net_if_held_sol": 0.15, "txs_since": 9},
                  {"d": 300, "vs_sold_pct": -40.0, "net_if_held_sol": -0.1}]},
        {"kind": "garm_ws_lag", "curve": "C9", "t": T0 + 2},
    ]


def _post(d, **kw):
    return boxgrad.ingest(d, "t0k", json.dumps(kw).encode(), now=T0 + 100000)


def test_ingest_splits_rows_and_feed_joins_trades(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    d = str(tmp_path)
    data = "".join(json.dumps(r) + "\n" for r in _rows())
    code, rep = _post(d, name="rows", ident="1-a", start=0, data=data)
    assert code == 200 and rep["offset"] == len(data.encode())
    assert _post(d, name="rows", ident="1-a", start=0, data=data)[1]["offset"] == len(data.encode())  # repeat ignored
    assert _post(d, name="fires", ident="1-a", start=0, data="")[0] == 400                            # dip names refused
    ev = open(os.path.join(d, "events.jsonl")).read()
    assert "sim" not in ev and ev.count("\n") == 2                       # slim, non-trade rows only
    assert open(os.path.join(d, "trades.jsonl")).read().count("\n") == 6
    f = boxgrad.feed(d, now=T0 + 100000)
    t = {x["curve"]: x for x in f["trades"]}
    assert t["C1"]["sell_after_mig_slots"] == 2 and t["C1"]["big_buy_sol"] == 40.0 and t["C1"]["net_pct"] == 10.0
    assert [h["pct"] for h in t["C1"]["hold_after"]] == [20.0, -40.0]    # v3 row wins over v2
    assert t["C2"]["bag"] is False and t["C2"]["counted"] is False
    a = f["stats"]["all"]
    assert a["n"] == 2 and a["no_bag"] == 1 and abs(a["total_sol"] - 0.0295) < 1e-9 and a["win_pct"] == 50.0
    assert a["exits"] == {"bot_migrated": 1, "self_crank": 1}
    assert a["hold_after"][0] == {"d": 60, "n": 1, "mean_pct": 20.0, "median_pct": 20.0, "up_pct": 100.0,
                                  "net_if_held_sol": 0.15, "net_sold_sol": 0.05}
    assert f["stats"]["last_24h"]["n"] == 1 and len(f["days"]) == 2
    assert f["triggers_24h"] == 0 and f["n_trades"] == 3                 # trigger is > 24 h before 'now'
    f2 = boxgrad.feed(d, now=T0 + 10)
    assert f2["skips_24h"] == [("busy", 1)] and f2["triggers_24h"] == 1
    assert boxdip.ingest(d, "t0k", json.dumps({"name": "rows", "ident": "1-a", "start": 0, "data": ""}).encode())[0] == 400


def _load_shipper():
    spec = importlib.util.spec_from_file_location("gradship", os.path.join(ROOT, "deploy/box-patches/gradship.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_route_and_shipper_end_to_end(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    monkeypatch.setenv("DASHBOARD_TOKEN", "dash")
    monkeypatch.setattr(boxdip, "data_dir", lambda c: str(tmp_path / "srv" / "boxdip"))
    cfg.health_port = 18793
    j = Journal(":memory:")
    board = dash.Dashboard(j, cfg, in_child=False)
    server = health.start_health_server(j, cfg, board)
    box = tmp_path / "box"
    box.mkdir()
    try:
        url = "http://127.0.0.1:18793/api/boxgrad/ingest"
        req = urllib.request.Request(url, data=b"{}", method="POST", headers={"X-Box-Token": "wrong"})
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("bad token accepted")
        except urllib.error.HTTPError as e:
            assert e.code == 401
        gs = _load_shipper()
        rows = box / "grad-ride.jsonl"
        rows.write_text("".join(json.dumps(r) + "\n" for r in _rows()[:3]))
        log = box / "grad-ride.log"
        log.write_text("[garm] start\nline2\npartial")
        sh = gs.Shipper(url, "t0k", str(box))
        assert set(sh.pass_once()) == {"grad-ride.jsonl", "grad-ride.log"}
        assert sh.pass_once() == {}
        with open(rows, "a") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in _rows()[3:]))
        log.write_text("[garm] start\n")                                 # restarted with '>' : truncated in place
        sent = sh.pass_once()
        assert "grad-ride.jsonl" in sent and sent.get("grad-ride.log") == len("[garm] start\n")
        sh2 = gs.Shipper(url, "t0k", str(box))                           # a restarted shipper finds the alias
        assert sh2.pass_once() == {}
        board.fetch_boxgrad()
        b = board.boxgrad
        assert b["n_trades"] == 3 and b["enabled"] and b["log"] == ["[garm] start", "line2", "[garm] start"]
        assert b["status"]["procs"] == [] and b["age_s"] is not None and b["age_s"] < 5
    finally:
        server.shutdown()


def test_shipper_reads_only_safe_settings(tmp_path, monkeypatch):
    gs = _load_shipper()
    env = b"GRAD_RIDE_HOLD_S=120\0CONFIRM=1\0GRAD_KEY=secret\0HELIUS_API_KEY=x\0GRAD_RPC_URL=u\0PATH=/bin\0"
    real_open = open

    def fake_open(p, *a, **k):
        if p == "/proc/42/environ":
            import io
            return io.BytesIO(env)
        return real_open(p, *a, **k)
    monkeypatch.setattr("builtins.open", fake_open)
    assert gs.safe_env("42") == {"GRAD_RIDE_HOLD_S": "120", "CONFIRM": "1"}


def test_page_has_the_grad_tab():
    assert 'id="v-boxgrad"' in dash.PAGE and "renderBoxgrad" in dash.PAGE and 'addEventListener("boxgrad"' in dash.PAGE
    assert 'href="#/grad"' in dash.PAGE


def _load_marks():
    spec = importlib.util.spec_from_file_location("gradmarks", os.path.join(ROOT, "deploy/box-patches/gradmarks.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _pool_tx(slot, bt, b0, q0, b1, q1, me=None, got=0):
    from tradingbot.grad_arm import gc
    def bal(b, q):
        return [{"accountIndex": 1, "owner": "POOL", "mint": "MINT", "uiTokenAmount": {"amount": str(b)}},
                {"accountIndex": 2, "owner": "POOL", "mint": gc.WSOL, "uiTokenAmount": {"amount": str(q)}}]
    keys = [me or "X"]
    return {"slot": slot, "blockTime": bt, "transaction": {"signatures": ["s%d" % slot], "message": {"accountKeys": keys}},
            "meta": {"err": None, "fee": 0, "preBalances": [0], "postBalances": [got],
                     "preTokenBalances": bal(b0, q0), "postTokenBalances": bal(b1, q1)}}


def test_gradmarks_prices_the_bag_at_marks_and_feed_shows_them(tmp_path, monkeypatch):
    import tradingbot.grad_arm as ga
    gm = _load_marks()
    E = 10 ** 9
    val0 = ga.cp.amount_out(100, 1000, 100 * E, 0)                     # bag value in our sell
    sell = _pool_tx(200, 1000, 1000, 100 * E, 1100, 100 * E - val0, me="ME", got=val0)
    marks = {990: _pool_tx(150, 990, 1000, 100 * E, 1000, 100 * E), 995: _pool_tx(170, 995, 1000, 100 * E, 1000, 200 * E)}
    calls = []

    def rpc(method, params):
        calls.append(method)
        if method == "getTransaction":
            return sell
        if method == "getBlockTime":
            assert params == [150]
            return 990
        lte = params[1]["filters"]["blockTime"]["lte"]
        return {"data": [sell] + [marks[k] for k in sorted(marks, reverse=True) if k <= lte]}  # sell is skipped
    d = str(tmp_path)
    trade = {"kind": "garm_trade", "ride": True, "curve": "C1", "mint": "MINT", "t": T0, "curve_max_cost": 9.0,
             "tokens": 100, "exit": "bot_migrated", "mig_seen": {"slot": 151},
             "sell": {"sell_sig": "S1", "sell_slot": 200}, "true_net_sol": 0.5, "variants": [{"sig": "B1"}]}
    after = {"kind": "garm_ride_after", "curve": "C1", "sell_sig": "S1", "mig_slot": 150}
    curve_sell = dict(trade, curve="C2", sell={"sell_sig": "S2", "on_curve": True})
    with open(os.path.join(d, "grad-ride.jsonl"), "w") as fh:
        for r in (trade, after, curve_sell):
            fh.write(json.dumps(r) + "\n")
    out = []
    assert gm.pass_once(d, rpc, "ME", None, ga, log=out.append) == 1          # the curve-sold trade is skipped
    row = json.loads(open(os.path.join(d, "grad-marks.jsonl")).read())
    assert row["hold_s"] == 10 and row["mig_slot"] == 150 and [x["s"] for x in row["marks"]] == [0, 5]
    assert row["marks"][0]["net_sol"] == 0.5                                  # same reserves as our sell
    gain = val0 / E * (ga.cp.amount_out(100, 1000, 200 * E, 0) / val0 - 1)
    assert abs(row["marks"][1]["net_sol"] - (0.5 + gain)) < 1e-6
    assert abs(row["cost_sol"] - (val0 / E - 0.5)) < 1e-6 and row["sell"]["net_sol"] == 0.5
    assert gm.pass_once(d, rpc, "ME", None, ga, log=out.append) == 0          # done once, never again
    # shipped as 'marks' and joined to the trade on the dashboard
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    sd = str(tmp_path / "srv")
    os.makedirs(sd)
    for name, fn in (("rows", "grad-ride.jsonl"), ("marks", "grad-marks.jsonl")):
        data = open(os.path.join(d, fn)).read()
        assert boxgrad.ingest(sd, "t0k", json.dumps({"name": name, "ident": "1-" + name, "start": 0,
                                                       "data": data}).encode(), now=T0 + 5)[0] == 200
    f = boxgrad.feed(sd, now=T0 + 10)
    t = {x["curve"]: x for x in f["trades"]}["C1"]
    assert [x["s"] for x in t["marks"]] == [0, 5] and t["marks_sell"]["s"] == 10 and t["mig_to_sell_s"] == 10
    m = f["stats"]["all"]["marks"]
    assert m[0]["s"] == 0 and m[0]["n"] == 1 and m[0]["net_sol"] == 0.5 and m[0]["net_sold_sol"] == 0.5
    assert "marks" not in {x["curve"]: x for x in f["trades"]}["C2"]           # curve sells get no marks


def test_net_pct_uses_real_cost():
    from tradingbot import boxgrad
    v = boxgrad._trade_view({"kind": "garm_trade", "curve_max_cost": 0.764, "cost_lam": 114092615,
                             "true_net_sol": -0.028, "tokens": 5}, None, None)
    assert v["cost_sol"] == 0.114092615 and v["net_pct"] == round(100 * -0.028 / 0.114092615, 2)
    v = boxgrad._trade_view({"kind": "garm_trade", "curve_max_cost": 0.5, "true_net_sol": 0.05, "tokens": 5}, None, None)
    assert v["cost_sol"] is None and v["net_pct"] == 10.0


def test_trade_view_nobag_gain_is_wallet_move():
    # 12-20 25WKKkk7: no bag but +2.9985 SOL = a wallet top-up, not P&L
    v = boxgrad._trade_view({"kind": "garm_trade", "ride": True, "tokens": 0, "true_net_sol": 2.9985}, None, None)
    assert v["net_sol"] is None and "outside the trade" in v["wallet_note"]
    st = boxgrad._stats([v])
    assert st["no_bag_sol"] == 0.0
    v2 = boxgrad._trade_view({"kind": "garm_trade", "ride": True, "tokens": 0, "true_net_sol": -0.0005}, None, None)
    assert v2["net_sol"] == -0.0005 and v2["wallet_note"] is None


def _crew_rows():
    return [
        {"kind": "garm_crew", "mode": "crew", "curve": "K1", "mint": "N1nnnnnnnn", "t": T0 + 10, "slot": 500,
         "skip": "not bundled (no curve buy in the migration slot)", "buyers": ["w"] * 50},
        {"kind": "garm_crew", "mode": "crew", "curve": "K2", "mint": "N2nnnnnnnn", "pool": "Q2", "t": T0 + 20,
         "slot": 600, "buys_in_slot": 3, "rts": 0.5, "top10": 0.3, "skip": "rts 0.500 > 0.35"},
        {"kind": "garm_trade", "crew": True, "ride": False, "mode": "crew", "curve": "K3", "mint": "N3nnnnnnnn",
         "pool": "Q3", "t": T0 + 30, "slot": 700, "crew_sol": 0.5, "tokens": 99, "cost_lam": 500_000_000,
         "landed_slot": 701, "land_slots_after_mig": 1, "pool_in_sol": 1.2, "rts": 0.2, "top10": 0.3,
         "exit": "hold_end", "true_net_sol": 0.05, "crew_net_sol": 0.05, "crew_ledger": [{"what": "buy"}],
         "sell": {"sold_by": "fanout"}, "variants": [{"sig": "CB3"}]},
        {"kind": "garm_crew_paper", "curve": "K4", "mint": "N4nnnnnnnn", "t": T0 + 40, "skip": "dry", "paper_pct": 8.0,
         "paper_net_sol": 0.04, "exit": "hold_end", "tp": {"path": [1, 2, 3], "hit": False}},
    ]


def test_crew_rows_get_their_own_section_and_stay_out_of_ride_totals(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    d = str(tmp_path)
    data = "".join(json.dumps(r) + "\n" for r in _rows() + _crew_rows())
    assert _post(d, name="rows", ident="1-a", start=0, data=data)[0] == 200
    crew = [json.loads(x) for x in open(os.path.join(d, "crew.jsonl"))]
    assert [r["kind"] for r in crew] == ["garm_crew", "garm_crew", "garm_crew_paper"]
    assert "buyers" not in crew[0] and crew[1]["rts"] == 0.5 and crew[2]["tp"] == {"hit": False}
    log = ("[garm] CREW N5nnnnnn MATCH slot 900: curve buys 4 (12.34 SOL), rts 0.21 top10 0.33, pool in +1.20 SOL, "
           "read +1 slots, crew - -> BUY 0.500 SOL\n"
           "[garm] CREW N3nnnnnn MATCH slot 700: curve buys 3 (9.00 SOL), rts 0.2 top10 0.3, pool in +1.20 SOL, "
           "read +1 slots, crew - -> BUY 0.500 SOL\n[garm] TRADE crew N3nnnnnn landed 701 exit hold_end net +0.0500 SOL\n")
    assert _post(d, name="log", ident="1-a", start=0, data=log)[0] == 200
    f = boxgrad.feed(d, now=T0 + 100)
    assert f["n_trades"] == 3 and all(not t["crew"] for t in f["trades"])            # ride numbers unchanged
    assert abs(f["stats"]["all"]["total_sol"] - 0.0295) < 1e-9
    c = f["crew"]
    assert c["n_trades"] == 1 and c["trades"][0]["net_pct"] == 10.0 and c["trades"][0]["rts"] == 0.2
    assert c["stats"]["all"]["n"] == 1 and c["buys_24h"] == 1
    assert [x["decision"] for x in c["decisions"]] == ["skip", "skip", "BUY"]
    assert c["skips_24h"][0][1] == 1
    assert c["paper"][0]["pct"] == 8.0 and c["paper_stats"]["n"] == 1
    assert [o["m8"] for o in c["open"]] == ["N5nnnnnn"]                               # N3 closed by its TRADE line
    o = c["open"][0]
    assert o["phase"] == "holding" and o["rts"] == 0.21 and o["pool_read_lag"] == 1 and o["buys_in_slot"] == 4


def test_crew_open_phase_and_dry_matches():
    L = ["[garm] CREW AAAAAAAA MATCH slot 1: curve buys 2 (3.00 SOL), rts 0.1 top10 0.2, pool in +0.50 SOL, read +1 "
         "slots, crew - -> BUY 0.500 SOL", "[garm] CREW AAAAAAAA exit hold_end: selling",
         "[garm] CREW BBBBBBBB MATCH slot 2: curve buys 2 (3.00 SOL), rts None top10 None, pool in +0.00 SOL, read +1 "
         "slots, crew - -> dry (GRAD_CREW_FIRE 0 or no --fire)"]
    o = boxgrad.crew_open_from_log(L)
    assert len(o) == 1 and o[0]["m8"] == "AAAAAAAA" and o[0]["phase"] == "selling"


def test_page_has_the_crew_section():
    assert 'id="bg-crew"' in dash.PAGE and "function renderGradCrew" in dash.PAGE and 'id="bg-cdec"' in dash.PAGE


def test_ride_measure_only_mode_and_skips(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    d = str(tmp_path)
    ev = [{"kind": "garm", "mode": "ride", "curve": "C9", "mint": "M9aaaaaaaa", "t": T0, "rem_sol": 5.1,
           "skip": "ride measure only (GRAD_RIDE_FIRE=0)"},
          {"kind": "garm", "mode": "ride", "curve": "C8", "mint": "M8aaaaaaaa", "t": T0 + 1, "skip": "rts 0.5 > 0.35"}]
    st = {"procs": [{"pid": 1, "cmd": "python grad_arm.py run --fire",
                     "env": {"CONFIRM": "1", "GRAD_RIDE_FIRE": "0", "GRAD_CREW": "1"}}]}
    assert _post(d, name="rows", ident="1-a", start=0, data="".join(json.dumps(r) + "\n" for r in ev),
                 status=st)[0] == 200
    f = boxgrad.feed(d, now=T0 + 100)
    assert f["ride_mode"]["mode"] == "measure" and f["measured_24h"] == 1
    assert [k for k, _ in f["skips_24h"]] == ["rts # > #"]                    # measure skip is not a miss (12-29: numbers grouped)
    assert f["by_curve"]["C9"]["measured"] and f["by_curve"]["C9"]["skip"] is None


def test_ride_mode_from_env_and_log():
    p = lambda env, cmd="grad_arm.py run --fire": {"procs": [{"cmd": cmd, "env": env}]}
    assert boxgrad.ride_mode({}, [])["mode"] == "stopped"
    assert boxgrad.ride_mode(p({"CONFIRM": "1"}, "grad_arm.py run"), [])["mode"] == "dry"
    assert boxgrad.ride_mode(p({"CONFIRM": "1", "GRAD_RIDE_FIRE": "1"}), [])["mode"] == "armed"
    start, meas = "[garm] RIDE: wait up to 180 s", "[garm] RIDE MEASURE ONLY (GRAD_RIDE_FIRE=0): ..."
    assert boxgrad.ride_mode(p({"CONFIRM": "1"}), [start, meas])["mode"] == "measure"
    assert boxgrad.ride_mode(p({"CONFIRM": "1"}), [start, meas, start])["mode"] == "armed"   # restarted without it
    assert "MEASURE ONLY" in dash.PAGE


def test_open_trades_card_at_top_of_grad_tab():
    from tradingbot import dashboard as d
    p = d.PAGE
    assert 'id="bg-opennow"' in p and 'function glOpenCols' in p
    # the open-trades card sits above the live curves card
    assert p.index('id="bg-opennow"') < p.index('id="bg-live"')


def test_grad_tab_has_ride_and_bundle_subsections():
    from tradingbot import dashboard as d
    p = d.PAGE
    for i in ('bg-subs', 'bg-ride-sec', 'bg-crew-sec', 'bg-cpstats'):
        assert p.count('id="%s"' % i) == 1
    # crew cards sit inside the bundle subsection, ride trades inside the ride one
    assert p.index('id="bg-crew-sec"') < p.index('id="bg-crew"')
    assert p.index('id="bg-ride-sec"') < p.index('id="bg-trades"') < p.index('id="bg-crew-sec"')
    assert 'function glSub' in p


def test_grad_subsection_wrappers_shrink_on_mobile():
    # main is a CSS grid: a wrapper div without min-width:0 lets wide tables
    # widen the whole page on a phone (12-22 regression)
    from tradingbot import dashboard as d
    p = d.PAGE
    assert '.gl-sec{display:grid;gap:24px;min-width:0}' in p
    assert '<div class="gl-sec" id="bg-ride-sec">' in p
    assert '<div class="gl-sec" id="bg-crew-sec" hidden>' in p


def test_hold_total_joins_marks_sell_and_hold_after():
    from tradingbot import boxgrad as bg
    # sold 20 s after the migration for +0.10 on a 1.0 SOL cost; marks before, hold-after after
    a = {"net_sol": 0.10, "cost_sol": 1.0, "mig_to_sell_s": 20,
         "marks": [{"s": 0, "net_sol": 0.0}, {"s": 5, "net_sol": 0.05}, {"s": 10, "net_sol": 0.08},
                   {"s": 15, "net_sol": None, "err": "x"}],
         "hold_after": [{"d": 5, "net_if_held_sol": 0.12}, {"d": 15, "net_if_held_sol": 0.20},
                        {"d": 30, "net_if_held_sol": -0.40}, {"d": 60, "net_if_held_sol": -0.10},
                        {"d": 120, "net_if_held_sol": 0.0}, {"d": 300, "net_if_held_sol": 0.5}]}
    pts, why = bg.total_hold_path(a)
    assert why is None and pts[0] == (0, 0.0, "mark") and (20, 0.10, "sell") in pts and (50, -0.40, "after") in pts
    assert bg.hold_total_value(pts, 20, 10) == (0.08, "exact")
    assert bg.hold_total_value(pts, 20, 20) == (0.10, "sell")
    assert bg.hold_total_value(pts, 20, 15) == (None, "mark missing / unreadable")
    assert bg.hold_total_value(pts, 20, 35) == (0.20, "exact")               # sell + 15
    n, how = bg.hold_total_value(pts, 20, 30)                                # between sell+5 (0.12) and sell+15 (0.20)
    assert how == "interp" and abs(n - 0.16) < 1e-9
    assert bg.hold_total_value(pts, 20, 320)[0] == 0.5
    assert bg.hold_total_value(pts, 20, 400) == (None, "beyond hold-after (sell + 300 s)")
    assert bg._stop_exit(pts, 60, 1.0) == (-0.40, True)                      # -40% at +50 s trips the -30% stop
    assert bg._stop_exit(pts, 45, 1.0) == (None, False)
    b = {"net_sol": -0.2, "cost_sol": 1.0, "mig_to_sell_s": 400, "marks": [{"s": s, "net_sol": -0.01} for s in bg.HOLD_TOTAL_S]}
    c = {"net_sol": 0.3, "cost_sol": 1.0}                                    # no marks row
    h = bg.hold_total([a, b, c])
    r = {x["s"]: x for x in h["rows"]}
    assert h["trades"] == 3 and h["with_marks"] == 2
    assert r[60]["n"] == 2 and r[60]["of"] == 3 and r[60]["interp"] == 1     # a interp (sell+40), b exact mark
    assert abs(r[60]["net_sol"] - (-0.30 - 0.01)) < 1e-6                      # a: -0.40 + (-0.10+0.40)*10/30
    assert r[60]["stopped"] == 1 and abs(r[60]["net_stop_sol"] - (-0.40 - 0.01)) < 1e-6
    assert abs(r[60]["net_sold_sol"] - (0.10 - 0.2)) < 1e-6
    assert dict(r[60]["missing"]) == {"no marks row (gradmarks has not priced this trade)": 1}
    assert r[15]["n"] == 1 and dict(r[15]["missing"])["mark missing / unreadable"] == 1
    assert h["common_n"] == 2 and [x["s"] for x in h["common"]] == [60, 120, 300]
    assert "bg-htot" in dash.PAGE and "Return if held N s from the migration" in dash.PAGE


def test_ride_gate_skips_parsed_for_history(tmp_path):
    """12-29 (Jerome): rts / top10 / top1 skips with value + limit reach the feed; skip table groups by reason."""
    assert boxgrad.ride_gate("rts 0.412 > GRAD_RIDE_MAX_RTS 0.350") == {"gate": "rts", "val": 0.412, "op": ">", "lim": 0.35}
    assert boxgrad.ride_gate("top10 0.512 >= GRAD_RIDE_MAX_TOP10 0.500")["op"] == ">="
    assert boxgrad.ride_gate("top10 unknown (balances loading)") == {"gate": "top10", "unknown": "balances loading"}
    assert boxgrad.ride_gate("busy") is None
    import time as _t
    now = _t.time()
    rows = [{"kind": "garm", "mode": "ride", "curve": "CV%d" % i, "mint": "MT%d" % i, "t": now - 10 + i,
             "skip": s} for i, s in enumerate(["rts 0.412 > GRAD_RIDE_MAX_RTS 0.350",
                                               "rts 0.500 > GRAD_RIDE_MAX_RTS 0.350",
                                               "top10 0.512 >= GRAD_RIDE_MAX_TOP10 0.500", "busy"])]
    os.makedirs(tmp_path, exist_ok=True)
    with open(os.path.join(tmp_path, "events.jsonl"), "w") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    f = boxgrad.feed(str(tmp_path), now=now)
    assert len(f["gate_skips"]) == 3 and f["gate_skips"][0]["gate"] == "top10"
    assert dict(f["skips_24h"])["rts # > GRAD_RIDE_MAX_RTS #"] == 2
    assert f["by_curve"]["CV0"]["gate"]["val"] == 0.412
    assert 'id="bg-gates"' in dash.PAGE and "gl-fail" in dash.PAGE


def test_completions_persist_across_restart(tmp_path, monkeypatch):
    """12-31 (Jerome: the completed curves list doesn't stay): every live snapshot's completions are stored by curve,
    survive a process restart, and feed() / live() serve the whole stored list (not just the box's newest 30)."""
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    d = str(tmp_path)
    for i in range(40):
        snap = {"curves": [], "completions": [{"curve": "C%02d" % i, "mint": "M%02d" % i, "t_complete": T0 + i}]}
        assert boxgrad.live_ingest("t0k", json.dumps(snap).encode(), now=T0 + i, d=d)[0] == 200
    snap = {"curves": [], "completions": [{"curve": "C05", "t_pool": T0 + 99, "lag_s": 94.0}]}   # a later update
    boxgrad.live_ingest("t0k", json.dumps(snap).encode(), now=T0 + 100, d=d)
    boxgrad._COMPS.update(dir=None, rows=None)              # as after a supermeme restart
    got = boxgrad.comps_list(d)
    assert len(got) == 40 and got[0]["curve"] == "C39"
    c05 = [r for r in got if r["curve"] == "C05"][0]
    assert c05["mint"] == "M05" and c05["lag_s"] == 94.0
    assert len(boxgrad.feed(d, now=T0 + 200)["completions"]) == 40
    assert len(boxgrad.live(d)[1]["completions"]) == 40
    assert "glComps" in dash.PAGE and "glCompsOnly" in dash.PAGE


def test_ride_misses_reasons_over_every_completed_curve(tmp_path, monkeypatch):
    """12-31 (Jerome: skip stats like the bundle trader's, incl. curves that completed outside our window): one reason
    per completed curve; 'data not loaded in time' apart from limit fails and 'history capped'."""
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    d = str(tmp_path)
    now = T0 + 5000
    ev = [{"kind": "garm_rpc_min", "t": T0 + 60 * i} for i in range(80)]
    ev += [{"kind": "garm", "mode": "ride", "mint": "MLIM", "curve": "CLIM", "t": T0 + 100,
            "skip": "rts 0.412 > GRAD_RIDE_MAX_RTS 0.350"},
           {"kind": "garm", "mode": "ride", "mint": "MLOAD", "curve": "CLOAD", "t": T0 + 200,
            "skip": "top10 unknown (history hist, chunks 0/6)"},
           {"kind": "garm", "mode": "ride", "mint": "MCAP", "curve": "CCAP", "t": T0 + 300,
            "skip": "rts unknown (history capped, chunks 0/0)"},
           {"kind": "garm", "mode": "ride", "mint": "MBUSY", "curve": "CBUSY", "t": T0 + 400,
            "skip": "busy (a trade is open)"},
           {"kind": "garm_shred_mig", "mint": "MWATCH", "curve": "CWATCH", "t": T0 + 500}]
    with open(os.path.join(d, "events.jsonl"), "w") as fh:
        fh.write("\n".join(json.dumps(r) for r in ev) + "\n")
    # migration feed: grad_watch rows through the real ingest path (slimmed)
    gw = []
    for i, m in enumerate(["MLIM", "MLOAD", "MCAP", "MBUSY", "MWATCH", "MFAR", "MSMALL", "MBAD", "MOFF"]):
        gw.append({"kind": "migration", "pool": "P" + m, "mint": m, "slot": 1000 + i, "seen_ts": T0 + 150 + 100 * i,
                   "follow": [[1, 2, 3]] * 50})
        seed = 0.4e9 if m == "MSMALL" else 85e9
        gw.append({"kind": "verify", "pool": "P" + m, "ok": m != "MBAD", "cls": "ok" if m != "MBAD" else "late_repeat",
                   "seed_sol": seed, "ts": T0 + 170 + 100 * i})
    raw = "\n".join(json.dumps(r) for r in gw) + "\n"
    assert _post(d, name="migs", ident="1-migs", start=0, data=raw)[0] == 200
    # MOFF completed long after the sniper's last minute row: sniper not running
    with open(os.path.join(d, "migs.jsonl"), "a") as fh:
        fh.write(json.dumps({"k": "m", "mint": "MOFF2", "pool": "POFF2", "ts": T0 + 4990}) + "\n")
        fh.write(json.dumps({"k": "v", "pool": "POFF2", "ok": True, "cls": "ok", "seed_sol": 85e9}) + "\n")
    # gradlive completions: one jumped past the cap, one inside the cap with no decision
    for c, left in (("MJUMP", 3.1), ("MIN", 0.8)):
        snap = {"curves": [], "completions": [{"curve": "C" + c, "mint": c, "t_complete": T0 + 1200,
                                               "left_before_sol": left, "cap_sol": 2.0, "seen_before": True}]}
        boxgrad.live_ingest("t0k", json.dumps(snap).encode(), now=T0 + 1200, d=d)
    f = boxgrad.feed(d, now=now)
    rm = f["ride_misses"]
    why = {r["mint"]: r["reason"] for r in rm["rows"]}
    assert why["MLIM"] == "limit: rts over"
    assert why["MLOAD"] == "data not loaded in time"
    assert why["MCAP"] == "history capped / credit budget"
    assert why["MBUSY"] == "busy (a trade open)"
    assert why["MWATCH"] == "watched, no trigger (window not logged)"
    assert why["MFAR"] == "never on our watch list"
    assert why["MJUMP"] == "jumped past the buy cap"
    assert why["MIN"] == "inside the cap, no decision"
    assert why["MOFF2"] == "sniper not running"
    assert "MSMALL" not in why and "MBAD" not in why
    ex = dict(rm["excluded"])
    assert ex["non-standard (seed outside 50-100 SOL)"] == 1 and ex["failed / repeat attempt (late_repeat)"] == 1
    assert rm["migs_on"] and rm["gl_window"]
    assert 'id="bg-miss"' in dash.PAGE and 'id="bg-missrows"' in dash.PAGE
    with open(os.path.join(d, "migs.jsonl")) as fh:
        assert "follow" not in fh.read()


def test_nobag_why_plain_words_for_stored_error_objects():
    from tradingbot import boxgrad as b
    r = {"crew": True, "tokens": 0, "landed_slot": "488800847",
         "landed_err": {"InstructionError": [6, {"Custom": 3012}]}}
    assert b.nobag_why(r).startswith("no pool:") and "3012" in b.nobag_why(r)
    r2 = {"crew": True, "tokens": 0, "landed_slot": 5, "landed_err": "{'InstructionError': [4, {'Custom': 6040}]}"}
    assert b.nobag_why(r2).startswith("price guard")
    r3 = {"tokens": 0, "landed_slot": 5, "landed_err": {"InstructionError": [3, {"Custom": 6005}]}}
    assert "already complete" in b.nobag_why(r3)
    assert b.nobag_why({"tokens": 0, "landed": None}).startswith("buy never landed")
    assert b.nobag_why({"tokens": 10}) is None
    assert b._trade_view(r, None, None)["why"].startswith("no pool:")


def test_crew_coins_groups_every_attempt_per_coin(tmp_path):
    # 01-02 8PWxjHVD: wait at 488806129, buy on the failed attempt at 488806131 (3012, re-armed 1), real migration
    # at 488806239 skipped on rts; an old slim wait row from events.jsonl, and a not-bundled-only coin left out
    d = str(tmp_path)
    t0 = 1798852500.0
    rows = [
        {"kind": "garm_crew_wait", "curve": "CUR8P", "mint": "8PWxjHVDmint", "pool": "POOL8P", "slot": 488806129,
         "t": t0, "ws_rem_sol": 7.8208},
        {"kind": "garm_trade", "crew": True, "curve": "CUR8P", "mint": "8PWxjHVDmint", "pool": "POOL8P",
         "slot": 488806131, "t": t0 + 1, "landed": 1, "landed_slot": 488806131, "crew_sol": 0.5,
         "landed_err": {"InstructionError": [6, {"Custom": 3012}]}, "rts": 0.3429, "top10": 0.2809, "rearm": 1,
         "waited": {"attempts": 2, "first_slot": 488806129, "slots": 2, "s": 0.28}, "true_net_sol": -0.0005},
        {"kind": "garm_crew", "curve": "CUR8P", "mint": "8PWxjHVDmint", "pool": "POOL8P", "slot": 488806239,
         "t": t0 + 45, "match": True, "skip": "rts 0.384 > GRAD_CREW_MAX_RTS 0.350", "rts": 0.384, "top10": 0.1368,
         "top1": 0.0155, "after_rearm": 1},
        {"kind": "garm_crew", "curve": "CURNB", "mint": "NBmint", "slot": 5, "t": t0,
         "skip": "not bundled (no curve buy in the migration slot)"},
    ]
    boxgrad._append(d, "rows", "\n".join(json.dumps(r) for r in rows).encode(), "run1", t0 + 50)
    # a pre-01-02 slim wait row (events.jsonl) for another coin
    with open(os.path.join(d, "events.jsonl"), "a") as fh:
        fh.write(json.dumps({"kind": "garm_crew_wait", "curve": "CUROLD", "mint": "OLDmint", "slot": 10,
                             "t": t0 - 5000}) + "\n")
    f = boxgrad.feed(d, now=t0 + 60)
    coins = f["crew"]["coins"]
    curves = [c["curve"] for c in coins]
    assert "CURNB" not in curves and curves[0] == "CUR8P" and "CUROLD" in curves
    c = coins[0]
    assert [a["act"] for a in c["attempts"]] == ["wait", "buy", "skip"]
    assert [a["slots_after_prev"] for a in c["attempts"]] == [None, 2, 108]
    assert "7.82 SOL from complete" in c["attempts"][0]["res"]
    assert c["attempts"][1]["res"].startswith("no bag: no pool") and "re-armed for the next migration (1)" \
        in c["attempts"][1]["res"]
    assert c["attempts"][1]["waited"].startswith("fired after 2 earlier attempts")
    assert c["attempts"][2]["res"] == "skipped: rts 0.384 > GRAD_CREW_MAX_RTS 0.350"
    assert c["attempts"][2]["rts"] == 0.384 and c["attempts"][2]["top1"] == 0.0155
    assert c["final"] == "not bought: rts 0.384 > GRAD_CREW_MAX_RTS 0.350" and not c["bought"]
    old = [x for x in coins if x["curve"] == "CUROLD"][0]
    assert old["final"].startswith("never fired")
