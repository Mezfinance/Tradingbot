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
