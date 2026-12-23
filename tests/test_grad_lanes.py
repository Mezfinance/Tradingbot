"""12-21 send lanes: staked + Sender posted at once on warm per-route connections."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ga = pytest.importorskip("tradingbot.grad_arm")


def _server(delay, log):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _reply(self, body):
            b = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            log.append(("GET", self.path, time.time()))
            self._reply({"ok": 1})

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n))
            log.append((req["method"], self.path, time.time()))
            if req["method"] == "sendTransaction":
                time.sleep(delay)
            self._reply({"jsonrpc": "2.0", "id": 1, "result": "SIG"})

        def log_message(self, *a):
            pass
    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


class _Fake:
    _lanes = ga.Arm._lanes
    _ride_buy_send = ga.Arm._ride_buy_send

    def __init__(self, rpc, sender):
        self.rpc_url, self.sender_swqos_url = rpc, sender
        self.clock, self.sleep = time.time, time.sleep
        self.http = ga.cp.Http()


def test_parallel_send_and_warm():
    slog, xlog = [], []
    s1, s2 = _server(0.3, slog), _server(0.0, xlog)
    f = _Fake("http://127.0.0.1:%d/?api-key=x" % s1.server_port,
              "http://127.0.0.1:%d/fast?swqos_only=true" % s2.server_port)
    lanes = f._lanes()
    time.sleep(0.3)
    assert [m for m, _, _ in slog] == ["getHealth"]               # staked warmed with getHealth
    assert xlog and xlog[0][:2] == ("GET", "/ping")               # sender warmed with /ping
    done, stop = [], threading.Event()
    t0 = time.time()
    f._ride_buy_send({"raw": "AAAA"}, done.append, stop)
    deadline = time.time() + 2
    while len(done) < 2 and time.time() < deadline:
        time.sleep(0.01)
    stop.set()
    by = {d["route"]: d for d in done}
    assert set(by) == {"staked", "sender"}
    first_sender = next(t for m, _, t in xlog if m == "sendTransaction")
    assert first_sender - t0 < 0.1                                # Sender did not wait for staked's 0.3 s reply
    assert by["staked"]["ms"] >= 290 and by["sender"]["sig"] == "SIG"
    assert lanes[0].dropped > 0                                   # resends dropped while staked is backlogged
    s1.shutdown(); s2.shutdown()


def test_sender_url_env(monkeypatch):
    monkeypatch.delenv("GRAD_SENDER_URL", raising=False)
    monkeypatch.delenv("HELIUS_MAIN_KEY", raising=False)
    monkeypatch.delenv("HELIUS_API_KEY", raising=False)
    assert ga.sender_url_from_env() == "http://fra-sender.helius-rpc.com/fast?swqos_only=true"   # no key: regional
    monkeypatch.setenv("GRAD_SENDER_URL", "ams")
    assert ga.sender_url_from_env() == "http://ams-sender.helius-rpc.com/fast?swqos_only=true"
    monkeypatch.setenv("GRAD_SENDER_URL", "off")
    assert ga.sender_url_from_env() is None
    assert "api-key" not in ga.SENDER_URL_DEFAULT
