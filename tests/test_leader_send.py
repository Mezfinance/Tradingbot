"""12-22 direct QUIC send to slot leaders (tradingbot/leader_send.py) + ride wiring + sendsplit read."""
import asyncio
import json
import socket
import threading
import time

import pytest

ls = pytest.importorskip("tradingbot.leader_send")
ga = pytest.importorskip("tradingbot.grad_arm")


def _tracker(slot=1000):
    tr = ls.LeaderTracker("http://127.0.0.1:1", start=False)
    tr.rpc_slot, tr.rpc_slot_t = slot, time.time()
    tr.leaders = {slot + i: ("A" if i < 4 else "B" if i < 8 else "A" if i < 12 else "C") for i in range(16)}
    return tr


def test_windows_distinct_leaders_and_hint():
    tr = _tracker()
    tr.tpu = {"A": ("1.2.3.4", 8009)}
    w = tr.windows(3)
    assert [x[1] for x in w] == ["A", "B", "C"]          # A's second window skipped
    assert w[0][2] == ("1.2.3.4", 8009) and w[1][2] is None
    tr.slot_hint = lambda: 1005                             # newer shred slot wins
    assert tr.slot() == 1005 and tr.windows(1)[0][1] == "B"


def test_send_without_address_is_counted_not_raised():
    tr = _tracker()
    s = ls.TpuSender(tr, start=False)
    info = s.send(b"x" * 10)
    assert info["slot"] == 1000 and all(not x[3] for x in info["leaders"])


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as u:
        u.bind(("127.0.0.1", 0))
        return u.getsockname()[1]


def test_quic_stream_reaches_local_leader():
    pytest.importorskip("aioquic")
    from aioquic.asyncio import serve
    from aioquic.asyncio.protocol import QuicConnectionProtocol
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.events import StreamDataReceived
    got = []

    class P(QuicConnectionProtocol):
        def quic_event_received(self, ev):
            if isinstance(ev, StreamDataReceived) and ev.end_stream:
                got.append(ev.data)
    cert, key = ls._client_identity()
    port = _free_port()

    def srv():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        cfg = QuicConfiguration(is_client=False, alpn_protocols=[ls.ALPN])
        cfg.certificate, cfg.private_key = cert, key
        loop.run_until_complete(serve("127.0.0.1", port, configuration=cfg, create_protocol=P))
        loop.run_forever()
    threading.Thread(target=srv, daemon=True).start()
    time.sleep(0.3)
    tr = _tracker()
    tr.tpu = {"A": ("127.0.0.1", port)}
    s = ls.TpuSender(tr)
    s.send(b"x" * 900)                                      # held until the connection is up, then sent
    deadline = time.time() + 3
    while not got and time.time() < deadline:
        time.sleep(0.02)
    assert got and got[0] == b"x" * 900
    assert s.status()["streams"] >= 1


class _Tpu:
    def __init__(self):
        self.raws = []

    def send(self, raw):
        self.raws.append(raw)
        return {"slot": 1, "leaders": [[0, "A", "1.2.3.4:8009", True]]}


class _Fake:
    _ride_buy_send = ga.Arm._ride_buy_send

    def __init__(self, tpu):
        self._tpu, self.clock, self.sleep = tpu, time.time, time.sleep

    def _lanes(self):
        return []


def test_ride_buy_sends_tpu_first_and_resends():
    t = _Tpu()
    done, stop = [], threading.Event()
    _Fake(t)._ride_buy_send({"raw": "AAAA"}, done.append, stop)
    assert done and done[0]["route"] == "tpu" and done[0]["leaders"][0][3]
    time.sleep(0.35)
    stop.set()
    assert len(t.raws) >= 3                                  # first send + resends every ~100 ms


def test_sendsplit_reads_rows(tmp_path):
    p = tmp_path / "r.jsonl"
    rows = [{"kind": "garm_shred_seen", "curve": "C1", "slot": 100, "ms": 120, "t": 10.0, "bkind": "buy"},
            {"kind": "garm_trade", "ride": True, "curve": "C1", "mint": "M1xxxxxxxx", "t": 10.6, "slot": 101,
             "landed_slot": 103, "landed_err": {"InstructionError": [3, {"Custom": 6005}]},
             "send_results": [{"route": "tpu", "leaders": [[0, "A", "x", True], [4, "B", None, False]]}]},
            {"kind": "garm_trade", "ride": False, "crew": True, "curve": "C2", "t": 11.0}]
    p.write_text("\n".join(json.dumps(r) for r in rows))
    lines = []
    import tradingbot.grad_arm as g
    real = g.time.time
    g.time.time = lambda: 20.0
    try:
        g.sendsplit_cli(str(p), hours=1, out=lines.append)
    finally:
        g.time.time = real
    txt = "\n".join(lines)
    assert "1 ride fires" in txt
    row = next(x for x in lines if x.startswith("M1xxxxxx"))
    assert "6005" in row and " 600 " in row and "tpu ready 1/2" in row


def test_sendsplit_class_against_push_and_landing():
    import tradingbot.grad_arm as g
    assert g.sendsplit_class(100, 100, 100) == "IN-SLOT"      # completer in the slot we landed in (EcNzfwMH shape)
    assert g.sendsplit_class(100, 100, 101) == "SEND"         # completer in our push slot, we landed next slot
    assert g.sendsplit_class(99, 100, 100) == "EARLY"
    assert g.sendsplit_class(None, 100, 100) == "?"


def test_sendsplit_chain_finds_the_completing_buy(tmp_path, monkeypatch):
    """The completer is the last successful tx before ours that paid SOL INTO the curve: a spam tx (no curve
    change) and the migration (SOL out) after it, and a later block position than ours, are skipped."""
    import tradingbot.grad_arm as g
    p = tmp_path / "r.jsonl"
    rows = [{"kind": "garm_shred_seen", "curve": "CURVE", "slot": 100, "ms": 40, "t": 10.0, "bkind": "buy"},
            {"kind": "garm_trade", "ride": True, "curve": "CURVE", "mint": "M1xxxxxxxx", "t": 10.01, "slot": 100,
             "rem_sol": 3.8, "landed_slot": 101, "landed_sig": "OURS",
             "landed_err": {"InstructionError": [3, {"Custom": 6005}]}}]
    p.write_text("\n".join(json.dumps(r) for r in rows))
    page1 = [{"signature": "n%d" % i, "slot": 200, "err": None} for i in range(1000)]
    page2 = [{"signature": "AFTER", "slot": 101, "err": None}, {"signature": "OURS", "slot": 101, "err": {"x": 1}},
             {"signature": "MIG", "slot": 101, "err": None}, {"signature": "SPAM", "slot": 101, "err": None},
             {"signature": "COMP", "slot": 101, "err": None}, {"signature": "B1", "slot": 100, "err": None},
             {"signature": "old", "slot": 90, "err": None}]
    into = {"AFTER": 5, "MIG": -85, "SPAM": 0, "COMP": 3, "B1": 1, "OURS": 0}
    calls = []

    def fake(url, method, params):
        calls.append(method)
        if method == "getSignaturesForAddress":
            return page2 if params[1].get("before") else page1
        if method == "getBlock":
            return {"signatures": ["x", "COMP", "y", "SPAM", "MIG", "OURS", "AFTER"] if params[0] == 101
                    else ["B1"]}
        sg = params[0]
        d = into[sg] * 10 ** 9
        return {"transaction": {"message": {"accountKeys": ["P_" + sg + "xxxxxx", "CURVE",
                                                            "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"],
                                            "instructions": [{"programIdIndex": 2, "data": ""}]}},
                "meta": {"err": None, "fee": 5000, "logMessages": [], "preBalances": [0, 100 * 10 ** 9, 0],
                         "postBalances": [0, 100 * 10 ** 9 + d, 0]}}
    monkeypatch.setattr(g, "cp_rpc", fake)
    monkeypatch.setenv("RPC", "http://x")
    monkeypatch.setattr(g.time, "time", lambda: 20.0)
    lines = []
    g.sendsplit_cli(str(p), hours=1, chain=True, out=lines.append)
    txt = "\n".join(lines)
    assert calls.count("getSignaturesForAddress") == 2
    assert "SEND (completer slot 101)" not in txt
    det = next(x for x in lines if x.startswith("M1xxxxxx") and "P_COMP" in x)
    assert det.split()[1] == "SEND" or det.split()[1] == "IN-SLOT"
    assert "IN-SLOT" in det and " 1 " in det and " 5 " in det and " 4 " in det and "pump" in det
    assert " 2 " in det  # buys from the push slot: B1 + COMP


def test_ws_slot_push_feeds_tracker_and_status():
    now = [1000.0]
    tr = ls.LeaderTracker("http://127.0.0.1:1", start=False, clock=lambda: now[0])
    tr.rpc_slot, tr.rpc_slot_t = 500, 1000.0
    tr.on_ws_message('{"jsonrpc":"2.0","method":"slotNotification","params":{"result":{"slot":504,"parent":503,"root":470},"subscription":1}}')
    tr.on_ws_message('{"jsonrpc":"2.0","result":7,"id":1}')          # subscribe ack ignored
    tr.on_ws_message('{"params":{"result":{"slot":502}}}')            # older push never moves it back
    assert tr.sources() == {"rpc": 500, "ws": 504, "hint": 0} and tr.slot() == 504
    now[0] += 4.0                                                     # ws extrapolates at most 2 slots, rpc up to 8
    assert tr.sources()["ws"] == 506 and tr.sources()["rpc"] == 508 and tr.slot() == 508
    ts = ls.TpuSender(tr, start=False)
    st = ts.status()
    assert st["slot"] == 508 and st["slot_ws"] == 506 and st["slot_rpc"] == 508 and ts.fanout == 3


def test_ws_url_from_env():
    assert ls.ws_url_from_env({"WS_ENDPOINT": "wss://x"}) == "wss://x"
    assert ls.ws_url_from_env({"HELIUS_API_KEY": "k"}).endswith("api-key=k")
    assert ls.ws_url_from_env({"WS_ENDPOINT": "wss://x", "TPU_SLOT_WS": "0"}) is None
    assert ls.ws_url_from_env({}) is None


def test_slot_rate_measured_from_polls():
    t = [100.0]
    tr = ls.LeaderTracker("http://x", clock=lambda: t[0], start=False)
    assert tr.slot_s == ls.SLOT_S_START
    tr.note_rate(1000, 100.0)
    tr.note_rate(1030, 106.6)       # 30 slots in 6.6 s = 0.22 s/slot
    assert abs(tr.slot_s - 0.22) < 1e-6
    tr.rpc_slot, tr.rpc_slot_t = 1030, 106.6
    t[0] = 106.6 + 0.45
    assert tr.sources()["rpc"] == 1032


def test_sigwatch_records_first_seen():
    w = ls.SigWatch(None)
    w._req[101] = "SIG"
    w.on_message('{"jsonrpc":"2.0","result":55,"id":101}')
    w.on_message('{"params":{"subscription":55,"result":{"context":{"slot":9},"value":{"err":null}}}}', now=5.0)
    w.on_message('{"params":{"subscription":55,"result":{"context":{"slot":10},"value":{"err":null}}}}', now=6.0)
    assert w.seen["SIG"] == (5.0, 9)


def test_race_cost_bound():
    total, fee, per = ls.race_cost(140, 2_000_000, 1_400, 100_000)
    assert fee == 7_800 and per["all"] == ls.SENDER_TIP + ls.JITO_MIN_TIP
    assert total == 20 * (7 * 7_800 + 5_000 + 1_000 + 100_000 + 5_000 + 6_000)
