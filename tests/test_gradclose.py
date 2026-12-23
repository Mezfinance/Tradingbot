"""12-18 Grad sniper Close button: supermeme close queue (boxgrad.close_*), the dashboard + box routes, and the box
worker deploy/box-patches/gradclose.py's pure helpers (request checks, sellbag result parsing)."""
import importlib.util
import json
import os
import urllib.error
import urllib.request

import pytest

from tradingbot import boxdip, boxgrad
from tradingbot import dashboard as dash
from tradingbot import health
from tradingbot.journal import Journal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
OTHER = "So11111111111111111111111111111111111111112"


def _load_worker():
    p = os.path.join(ROOT, "deploy", "box-patches", "gradclose.py")
    spec = importlib.util.spec_from_file_location("gradclose_t", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _snap(now, mints=(MINT,)):
    body = json.dumps({"curves": [], "open": [{"mint": m} for m in mints]}).encode()
    assert boxgrad.live_ingest("tok", body, now=now)[0] == 200


def test_close_request_checks_and_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "tok")
    d = str(tmp_path)
    _snap(1000.0)
    with pytest.raises(ValueError, match="CLOSE"):
        boxgrad.close_request(d, MINT, "close", now=1001.0)
    with pytest.raises(ValueError, match="bad mint"):
        boxgrad.close_request(d, "0OIl" * 10, "CLOSE", now=1001.0)
    with pytest.raises(ValueError, match="no open bag"):
        boxgrad.close_request(d, OTHER, "CLOSE", now=1001.0)
    with pytest.raises(ValueError, match="stale"):
        boxgrad.close_request(d, MINT, "CLOSE", now=1000.0 + boxgrad.LIVE_FRESH_S + 1)
    r = boxgrad.close_request(d, MINT, "CLOSE", now=1001.0)
    assert r["ok"] and r["id"].endswith(MINT[:8])
    with pytest.raises(ValueError, match="already pending"):
        boxgrad.close_request(d, MINT, "CLOSE", now=1002.0)
    # box side: token checked, pending listed, result recorded
    assert boxgrad.close_pending(d, "bad", now=1003.0)[0] == 401
    code, p = boxgrad.close_pending(d, "tok", now=1003.0)
    assert code == 200 and [x["id"] for x in p["pending"]] == [r["id"]]
    assert boxgrad.close_result(d, "tok", b'{"id":"x","state":"weird"}')[0] == 400
    assert boxgrad.close_result(d, "tok", b'{"id":"nope","state":"done"}')[0] == 404
    assert boxgrad.close_result(d, "tok", json.dumps({"id": r["id"], "state": "running"}).encode(), now=1004.0)[0] == 200
    assert boxgrad.close_pending(d, "tok", now=1005.0)[1]["pending"] == []          # running: not handed out again
    with pytest.raises(ValueError, match="already running"):
        boxgrad.close_request(d, MINT, "CLOSE", now=1005.0)
    res = {"id": r["id"], "state": "done", "sig": "SIG1", "sol_out": 0.42, "where": "pool", "out": "x" * 9000}
    assert boxgrad.close_result(d, "tok", json.dumps(res).encode(), now=1010.0)[0] == 200
    row = boxgrad.closes(d, now=1011.0)[0]
    assert row["state"] == "done" and row["sig"] == "SIG1" and row["sol_out"] == 0.42 and len(row["out"]) == 4000
    _, snap = boxgrad.live(d)
    assert snap["closes"][0]["id"] == r["id"]
    # a done close doesn't block a new one for the same mint
    _snap(1020.0)
    assert boxgrad.close_request(d, MINT, "CLOSE", now=1021.0)["ok"]


def test_close_request_expires_unpicked(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "tok")
    d = str(tmp_path)
    _snap(2000.0)
    r = boxgrad.close_request(d, MINT, "CLOSE", now=2001.0)
    code, p = boxgrad.close_pending(d, "tok", now=2001.0 + boxgrad.CLOSE_TTL_S + 1)
    assert code == 200 and p["pending"] == []
    row = boxgrad.closes(d, now=2200.0)[0]
    assert row["id"] == r["id"] and row["state"] == "expired"


def test_close_routes_need_sign_in_and_box_token(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "t0k")
    monkeypatch.setenv("DASHBOARD_TOKEN", "dash")
    monkeypatch.setattr(boxdip, "data_dir", lambda c: str(tmp_path / "srv" / "boxdip"))
    cfg.health_port = 18794
    j = Journal(":memory:")
    board = dash.Dashboard(j, cfg, in_child=False)
    server = health.start_health_server(j, cfg, board)
    base = "http://127.0.0.1:18794"

    def post(path, body, headers=None):
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                     headers=dict({"Content-Type": "application/json"}, **(headers or {})))
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, raw.decode()

    try:
        _snap_now = __import__("time").time()
        assert boxgrad.live_ingest("t0k", json.dumps({"curves": [], "open": [{"mint": MINT}]}).encode(),
                                   now=_snap_now)[0] == 200
        assert post("/api/boxgrad/close", {"mint": MINT, "confirm": "CLOSE"})[0] == 401          # not signed in
        code, r = post("/api/boxgrad/close?key=dash", {"mint": MINT, "confirm": "nope"})
        assert code == 400 and "CLOSE" in r["error"]
        code, r = post("/api/boxgrad/close?key=dash", {"mint": MINT, "confirm": "CLOSE"})
        assert code == 200 and r["ok"]
        assert post("/api/boxgrad/close/pending", {}, {"X-Box-Token": "bad"})[0] == 401
        code, p = post("/api/boxgrad/close/pending", {}, {"X-Box-Token": "t0k"})
        assert code == 200 and p["pending"][0]["mint"] == MINT
        code, _ = post("/api/boxgrad/close/result", {"id": r["id"], "state": "failed", "msg": "no pool"},
                       {"X-Box-Token": "t0k"})
        assert code == 200
        assert boxgrad.closes(boxgrad.data_dir(cfg))[0]["msg"] == "no pool"
    finally:
        server.shutdown()


def test_worker_check_request():
    w = _load_worker()
    held = {MINT: 5, OTHER: 0}.get
    req = {"id": "1-a", "mint": MINT, "t": 100.0}
    assert w.check_request(req, 101.0, set(), held) is None
    assert w.check_request(req, 101.0, {"1-a"}, held) == "already handled"
    assert "older" in w.check_request(req, 100.0 + w.MAX_AGE_S + 1, set(), held)
    assert "holds none" in w.check_request(dict(req, mint=OTHER), 101.0, set(), held)
    assert "balance" in w.check_request(dict(req, mint=MINT), 101.0, set(), lambda m: None)
    assert w.check_request(dict(req, mint="bad!"), 101.0, set(), held) == "bad mint"


def test_worker_result_parsing_and_command():
    w = _load_worker()
    assert "--apply" in w.SELL_CMD                                   # sellbag is a dry run without it
    live = 'log line\n{"ok": true, "sig": "S", "sol_out": 0.3, "where": "pool", "tokens": 9, "left": 0}\n'
    r = w.result_from(0, live)
    assert r["state"] == "done" and r["sig"] == "S" and r["sol_out"] == 0.3 and r["msg"] == "sold"
    r = w.result_from(0, '{"ok": true, "dry": true, "mint": "M", "tokens": 9, "where": "pool"}\n')
    assert r["state"] == "failed" and "dry" in r["msg"]                # a dry run never reads as sold
    r = w.result_from(2, '{"ok": false, "error": "pool not created yet", "mint": "M"}\n')
    assert r["state"] == "failed" and r["msg"] == "pool not created yet"
    assert w.result_from(0, "no json at all\n")["state"] == "failed"
    assert w.result_from(-9, "timeout")["state"] == "failed"
    assert w.last_json('a\n{"x": 1}\n\n') == {"x": 1} and w.last_json("") == {}


def test_block_button_end_to_end(tmp_path, monkeypatch):
    """12-23 Block button: page queues -> box gradclose syncs + applies -> grad_arm watcher loads + heartbeats ->
    dashboard shows confirmed only then; box down = refused at the page; unblock the same way."""
    import shutil
    import time as _t
    monkeypatch.setenv("TB_BOXDIP_TOKEN", "tok")
    srv, box = str(tmp_path / "srv"), str(tmp_path / "box")
    os.makedirs(box)
    shutil.copy(os.path.join(ROOT, "tradingbot", "grad_blocks.py"), box)
    m = _load_worker()
    monkeypatch.setattr(m, "log", lambda s: None)
    curve, mint = OTHER, MINT
    boxgrad._BLOCK_SYNC.update(rx=None, file={}, arm=None, err=None)
    with pytest.raises(ValueError, match="not answering"):
        boxgrad.block_request(srv, curve, mint, "ABC", now=_t.time())

    def fake_post(url, tok, body):
        b = json.dumps(body).encode()
        code, reply = (boxgrad.block_sync(srv, tok, b) if url.endswith("/sync") else boxgrad.block_result(srv, tok, b))
        assert code == 200, reply
        return reply

    assert m.block_step("http://x", "tok", box, post_fn=fake_post) == []
    v = boxgrad.blocks(srv)
    assert v["box_ok"] and not v["arm_ok"] and v["keys"] == {}
    r = boxgrad.block_request(srv, curve, mint, "ABC")
    with pytest.raises(ValueError, match="already pending"):
        boxgrad.block_request(srv, curve, mint, "ABC")
    assert m.block_step("http://x", "tok", box, post_fn=fake_post) == [r["id"]]
    assert m.block_step("http://x", "tok", box, post_fn=fake_post) == []             # applied once
    gbm = m._gblk(box)
    assert gbm.load(os.path.join(box, gbm.BLOCK_FILE))[curve]["by"] == "dashboard"
    v = boxgrad.blocks(srv)
    assert v["file"] and v["keys"] == {} and v["requests"][0]["state"] == "done"   # on file, sniper not confirming
    w = gbm.Watcher(box, log=lambda s: None)                                        # the running grad_arm
    w.poll()
    w.heartbeat(force=True)
    m.block_step("http://x", "tok", box, post_fn=fake_post)
    v = boxgrad.blocks(srv)
    assert v["arm_ok"] and v["keys"][curve] == curve and v["keys"][mint] == curve and w.hit(mint)
    r2 = boxgrad.block_request(srv, curve, None, None, action="unblock")
    m.block_step("http://x", "tok", box, post_fn=fake_post)
    w.poll()
    w.heartbeat(force=True)
    m.block_step("http://x", "tok", box, post_fn=fake_post)
    v = boxgrad.blocks(srv)
    assert v["keys"] == {} and v["requests"][0]["id"] == r2["id"] and w.hit(mint) is None
    # live snapshot carries the view
    boxgrad.live_ingest("tok", json.dumps({"curves": [], "open": []}).encode())
    assert "blocks" in boxgrad.live(srv)[1]
    with pytest.raises(ValueError, match="bad curve"):
        boxgrad.block_request(srv, "0OIl" * 10)
