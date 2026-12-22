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
