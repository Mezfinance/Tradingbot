"""12-11 box dip runner on the dashboard: boxdip.ingest (idempotent, gap-refusing), boxdip.feed, the /api/boxdip/ingest
route (own token, no dashboard sign-in) and the box shipper deploy/box-patches/dipship.py end to end."""
import importlib.util
import json
import os
import urllib.request

from tradingbot import boxdip
from tradingbot import dashboard as dash
from tradingbot import health
from tradingbot.journal import Journal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _post(d, tok, **kw):
    return boxdip.ingest(d, tok, json.dumps(kw).encode())


def test_ingest_is_idempotent_trims_overlaps_and_refuses_gaps(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    d = str(tmp_path / "bd")
    assert _post(d, "nope", name="fires", ident="1-a", start=0, data="")[0] == 401
    monkeypatch.delenv("TB_BOXDIP_TOKEN")
    assert _post(d, "t0k", name="fires", ident="1-a", start=0, data="")[0] == 404
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    l1, l2 = '{"kind":"dip","pool":"P","slot":10}\n', '{"kind":"dip_mid","pool":"P","slot":10,"mid_net":0.02}\n'
    code, rep = _post(d, "t0k", name="fires", ident="1-a", start=0, data=l1)
    assert code == 200 and rep["offset"] == len(l1)
    assert _post(d, "t0k", name="fires", ident="1-a", start=0, data=l1)[1]["offset"] == len(l1)   # repeat ignored
    code, rep = _post(d, "t0k", name="fires", ident="1-a", start=0, data=l1 + l2)                 # overlap trimmed
    assert rep["offset"] == len(l1 + l2)
    code, rep = _post(d, "t0k", name="fires", ident="1-a", start=999, data=l1)                    # gap refused
    assert code == 409 and rep["offset"] == len(l1 + l2)
    assert _post(d, "t0k", name="fires", ident="1-a", start=0, data="half")[0] == 400             # partial line
    assert _post(d, "t0k", name="bad", ident="1-a", start=0, data="")[0] == 400
    rows = [json.loads(x) for x in open(os.path.join(d, "fires.jsonl"))]
    assert len(rows) == 2 and rows[0]["_run"] == "1-a" and "_rx" in rows[0]


def test_feed_joins_fires_and_results_and_counts_trades(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    d = str(tmp_path / "bd")
    fires = [{"kind": "dip", "pool": "P%d" % i, "slot": 100 + i, "move_fire": -0.25, "sol": 40e9, "size_lamports": 2e8,
              "act10": 7 if i % 2 else 2, "watched_slots": 10, "trade_ok": True, "hold": 4} for i in range(4)]
    mids = [{"kind": "dip_mid", "pool": "P%d" % i, "slot": 100 + i, "mid_net": 0.01 * (i - 1), "trap": False,
             "net_h2": 0.005} for i in range(3)]
    data = "".join(json.dumps(r) + "\n" for r in fires + mids)
    _post(d, "t0k", name="fires", ident="9-x", start=0, data=data, status={"procs": ["python run_localshred.py --fire"]})
    tr = [{"ts": 1000.0, "pool": "P1", "landed": True, "true_net": -0.4, "bal_delta_lam": -110_000_000},
          {"ts": 1001.0, "pool": "P3", "landed": False, "why": "slippage"}]
    _post(d, "t0k", name="trades", ident="5-y", start=0, data="".join(json.dumps(r) + "\n" for r in tr))
    _post(d, "t0k", name="log", ident="6-z", start=500, data="[dip #1] hello\n[dip-mid] x\n")
    f = boxdip.feed(d)
    assert f["n_fires"] == 4 and f["stats"]["all"]["n"] == 3 and f["stats"]["busy"]["n"] == 1   # P1 busy with a result
    assert f["fires"][-1]["slot"] == 103 and f["fires"][-1]["mid_net"] is None                   # newest, pending
    assert abs(f["fires"][0]["t"] - (f["fires"][-1]["t"] - 3 * boxdip.SLOT_S)) < 1e-6           # slot-anchored time
    assert f["trade_stats"]["landed"] == 1 and f["trade_stats"]["dropped"] == 1
    assert abs(f["trade_stats"]["wallet_sol"] + 0.11) < 1e-9
    assert f["log"] == ["[dip #1] hello", "[dip-mid] x"] and f["status"]["procs"]


def _load_shipper():
    spec = importlib.util.spec_from_file_location("dipship", os.path.join(ROOT, "deploy/box-patches/dipship.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_route_and_shipper_end_to_end_with_rotation(cfg, tmp_path, monkeypatch):
    """The shipper sends through the real health server route (no dashboard sign-in, own token); a second pass sends
    only new lines; the start script moving the fires file aside finishes the old segment and starts a new one; the
    dashboard payload carries both runs."""
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    monkeypatch.setenv("DASHBOARD_TOKEN", "dash")
    monkeypatch.setattr(boxdip, "data_dir", lambda c: str(tmp_path / "bd"))
    cfg.health_port = 18791
    j = Journal(":memory:")
    board = dash.Dashboard(j, cfg, in_child=False)
    server = health.start_health_server(j, cfg, board)
    box = tmp_path / "box"
    box.mkdir()
    try:
        url = "http://127.0.0.1:18791/api/boxdip/ingest"
        req = urllib.request.Request(url, data=b"{}", method="POST", headers={"X-Box-Token": "wrong"})
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("bad token accepted")
        except urllib.error.HTTPError as e:
            assert e.code == 401
        ds = _load_shipper()
        fires = box / "dip-fires.jsonl"
        fires.write_text(json.dumps({"kind": "dip", "pool": "A", "slot": 1, "move_fire": -0.2, "sol": 1e10,
                                     "size_lamports": 1}) + "\n")
        (box / "nojito-trades.jsonl").write_text(json.dumps({"ts": 5.0, "pool": "A", "landed": True}) + "\n")
        (box / "dip-measure.log").write_text("line1\nline2\npartial")
        sh = ds.Shipper(url, "t0k", str(box))
        sent = sh.pass_once()
        assert set(sent) == {"dip-fires.jsonl", "nojito-trades.jsonl", "dip-measure.log"}
        assert sh.pass_once() == {}                                          # nothing new
        with open(fires, "a") as fh:
            fh.write(json.dumps({"kind": "dip", "pool": "A", "slot": 2, "move_fire": -0.3, "sol": 1e10,
                                 "size_lamports": 1}) + "\n")
        os.rename(fires, box / "dip-fires-old-20261211-000000.jsonl")       # start_dip10.sh moves it aside
        fires.write_text(json.dumps({"kind": "dip", "pool": "B", "slot": 9, "move_fire": -0.4, "sol": 1e10,
                                     "size_lamports": 1}) + "\n")
        sent = sh.pass_once()
        assert "dip-fires-old-20261211-000000.jsonl" in sent and "dip-fires.jsonl" in sent
        board.fetch_boxdip()
        b = board.boxdip
        assert [f["slot"] for f in b["fires"]] == [1, 2, 9] and len({f["run"] for f in b["fires"]}) == 2
        assert b["log"] == ["line1", "line2"] and b["enabled"] and len(b["trades"]) == 1
        assert b["age_s"] is not None and b["age_s"] < 5
    finally:
        server.shutdown()


def test_page_has_the_box_dip_tab():
    assert 'id="v-boxdip"' in dash.PAGE and "renderBoxdip" in dash.PAGE and 'addEventListener("boxdip"' in dash.PAGE


def test_shipper_ident_is_stable_while_the_file_grows(tmp_path):
    ds = _load_shipper()
    p = tmp_path / "f.jsonl"
    p.write_text("partial")
    assert ds.ident(str(p)) is None                      # no complete first line yet
    p.write_text('{"a":1}\n')
    i0 = ds.ident(str(p))
    with open(p, "a") as fh:
        fh.write("x" * 1000 + "\n")
    assert ds.ident(str(p)) == i0


def test_feed_splits_runs_and_counts_trades_with_no_row(tmp_path, monkeypatch):
    """n_trades restarts at 1 each run; a gap inside a run = a trade the log numbered whose row was never written."""
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    d = str(tmp_path / "bd")
    rows = [{"ts": 1.0, "landed": True, "n_trades": 1, "bal_delta_lam": -1e8},
            {"ts": 2.0, "landed": True, "n_trades": 2, "bal_delta_lam": 1e7},
            {"ts": 3.0, "landed": False, "why": "slip"},
            {"ts": 4.0, "landed": True, "n_trades": 1, "bal_delta_lam": 2e7},        # run 2
            {"ts": 5.0, "landed": True, "n_trades": 4, "bal_delta_lam": 0}]          # #2, #3 have no row
    _post(d, "t0k", name="trades", ident="5-y", start=0, data="".join(json.dumps(r) + "\n" for r in rows))
    f = boxdip.feed(d)
    T = f["trade_stats"]
    assert T["landed"] == 4 and T["dropped"] == 1 and T["runs"] == 2 and T["missing_rows"] == 2
    assert [r["landed"] for r in f["runs"]] == [2, 2] and [r["max_no"] for r in f["runs"]] == [2, 4]
    assert [t["run_no"] for t in f["trades"]] == [1, 1, 1, 2, 2]


def test_shipper_reports_the_wallet_balance(tmp_path, monkeypatch):
    ds = _load_shipper()
    monkeypatch.setattr(ds, "sol_balance", lambda rpc, a: 1.2345)
    sent = []
    sh = ds.Shipper("http://x", "t", str(tmp_path), wallet="WaLLet111")
    sh.post = lambda name, i, start, data, status=None: sent.append(status) or {}
    sh.pass_once()
    assert sent[-1]["wallet"]["addr"] == "WaLLet111" and sent[-1]["wallet"]["sol"] == 1.2345


def test_capital_account_counts_deposits_once_and_prices_book_pnl(tmp_path, monkeypatch):
    """12-12 (Jerome funded the dip wallet from the drift account): capital rows ship as their own stream, a repeated
    signature counts once, a withdrawal takes capital out, book P&L = wallet SOL - capital in."""
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    d = str(tmp_path / "bd")
    rows = [{"ts": 1.0, "kind": "opening", "sol": 1.23}, {"ts": 2.0, "kind": "deposit", "sol": 0.5, "usd": 100, "sig": "S1"},
            {"ts": 3.0, "kind": "deposit", "sol": 0.5, "usd": 100, "sig": "S1"}, {"ts": 4.0, "kind": "withdraw", "sol": 0.2},
            {"ts": 5.0, "kind": "junk", "sol": 9}]
    data = "".join(json.dumps(r) + "\n" for r in rows)
    assert _post(d, "t0k", name="capital", ident="7-c", start=0, data=data,
                 status={"wallet": {"addr": "W", "sol": 0.9}})[0] == 200
    c = boxdip.feed(d)["capital"]
    assert len(c["rows"]) == 3 and abs(c["in_sol"] - 1.53) < 1e-9 and abs(c["pnl_sol"] - (0.9 - 1.53)) < 1e-9
    assert boxdip.capital_summary([], 1.0) == {"rows": [], "in_sol": 0.0, "in_usd": None, "pnl_sol": None}


def test_dipcapital_reads_the_deposit_from_the_tx_and_refuses_repeats(tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("dipcapital", os.path.join(ROOT, "deploy", "box-patches", "dipcapital.py"))
    dc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dc)
    tx = {"blockTime": 1800000000, "transaction": {"message": {"accountKeys": ["FROM", "DIPW"]}},
          "meta": {"err": None, "preBalances": [9_000_000_000, 341_600_000], "postBalances": [8_399_995_000, 941_600_000]}}
    monkeypatch.setattr(dc, "rpc", lambda m, p, url=None: tx if m == "getTransaction" else {"value": 941_600_000})
    led = str(tmp_path / "cap.jsonl")
    assert dc.main(["add", "--ledger", led, "--wallet", "DIPW", "--sig", "SIG1", "--usd", "100", "--src", "drift"]) == 0
    assert not os.path.exists(led)                                        # dry run writes nothing
    dc.main(["add", "--ledger", led, "--wallet", "DIPW", "--sig", "SIG1", "--usd", "100", "--src", "drift", "--apply"])
    row = json.loads(open(led).read())
    assert row["kind"] == "deposit" and abs(row["sol"] - 0.6) < 1e-12 and row["ts"] == 1800000000.0
    try:
        dc.main(["add", "--ledger", led, "--wallet", "DIPW", "--sig", "SIG1", "--apply"])
        assert False, "repeat accepted"
    except SystemExit as e:
        assert "already" in str(e)
    try:
        dc.main(["add", "--ledger", led, "--wallet", "FROM", "--sig", "SIG2", "--apply"])   # sender lost SOL: not a deposit
        assert False
    except SystemExit as e:
        assert "did not gain" in str(e)
    dc.main(["add", "--ledger", led, "--kind", "opening", "--sol", "1.23", "--ts", "2026-12-11T01:30", "--apply"])
    capsys.readouterr()
    dc.main(["show", "--ledger", led, "--wallet", "DIPW"])
    out = capsys.readouterr().out
    assert "capital in 1.830000 SOL" in out and "-0.888400 SOL" in out


def test_per_run_stats_pulls_landing_and_holds(tmp_path, monkeypatch):
    """12-16 (Jerome): trapped = real loss 90%+ or a pull before our sell landed; a pull the trigger saw later in its
    measure window is 'dodged', not a trap; mean ex-traps keeps the dodged trades."""
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    d = str(tmp_path / "bd")
    fires = [{"kind": "dip_mid", "pool": "P1", "slot": 100, "hold": 4, "mid_net": 0.02, "trap": False},
             # pulled in N+4 (net_h1..3 fine): our sell landed at N+1+3 = N+4 -> not before, dodged
             {"kind": "dip_mid", "pool": "P2", "slot": 201, "hold": 4, "trap": True, "mid_net": -1.0,
              "net_h1": 0.01, "net_h2": 0.0, "net_h3": 0.01},
             # pulled by N+2, sell at N+1+3 -> trapped (partial loss)
             {"kind": "dip_mid", "pool": "P6", "slot": 300, "hold": 4, "trap": True, "mid_net": -1.0,
              "net_h1": 0.01, "net_h2": -1.0, "net_h3": -1.0}]
    _post(d, "t0k", name="fires", ident="1-f", start=0, data="".join(json.dumps(r) + "\n" for r in fires))
    tr = [{"ts": 1, "landed": True, "n_trades": 1, "pool": "P1", "sig_slot": 100, "true_net": 0.04, "sig_to_buy": 1,
           "land_slots": 1, "hold_slots": 3, "lam": 3e8, "bal_delta_lam": 1e7},
          {"ts": 2, "landed": True, "n_trades": 2, "pool": "P2", "sig_slot": 200, "true_net": -0.02, "sig_to_buy": 1,
           "land_slots": 2, "hold_slots": 3, "lam": 1e8, "bal_delta_lam": -3e7},
          {"ts": 3, "landed": False, "pool": "P3"},
          {"ts": 4, "landed": True, "n_trades": 3, "pool": "P6", "sig_slot": 300, "true_net": -0.4, "sig_to_buy": 1,
           "hold_slots": 3, "lam": 2e8},
          {"ts": 5, "landed": True, "n_trades": 1, "pool": "P4", "sig_slot": 9, "true_net": -0.95, "sig_to_buy": 1,
           "hold_slots": 3, "lam": 2e8, "bal_delta_lam": -2e8},                             # run 2, no mid row
          {"ts": 6, "landed": True, "n_trades": 2, "pool": "P5", "sig_slot": 9, "true_net": 0.1, "hold_slots": 6}]
    _post(d, "t0k", name="trades", ident="2-t", start=0, data="".join(json.dumps(r) + "\n" for r in tr))
    f = boxdip.feed(d)
    r1, r2 = f["runs"]
    assert [t["trap_state"] for t in f["trades"] if t["landed"]] == ["clean", "dodged", "trapped", "trapped", "clean"]
    assert r1["n"] == 3 and r1["pulls"] == 1 and r1["dodged"] == 1 and r1["dropped"] == 1
    assert abs(r1["mean_ex_trap_pct"] - 1.0) < 1e-9 and r1["n_ex_trap"] == 2
    assert r1["land_n"] == 1 and r1["holds"] == {"3": 3}
    assert r2["pulls"] == 1 and r2["dodged"] == 0 and abs(r2["mean_ex_trap_pct"] - 10.0) < 1e-9
    assert r2["holds"] == {"3": 1, "5+": 1}
    assert f["run_all"]["n"] == 5 and f["run_all"]["pulls"] == 2 and f["run_all"]["dodged"] == 1
