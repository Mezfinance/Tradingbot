import base64
import json

from tradingbot import grad_curve as G


def curve_bytes(vt, vq, rt, rq, complete=False):
    b = bytearray(G.CURVE_DISC)
    for v in (vt, vq, rt, rq, 10**15):
        b += int(v).to_bytes(8, "little")
    b += bytes([1 if complete else 0]) + bytes(32) + bytes(2) + bytes(32)
    return bytes(b)


def push(slot, pk, raw):
    return {"jsonrpc": "2.0", "method": "programNotification",
            "params": {"result": {"context": {"slot": slot},
                                  "value": {"pubkey": pk, "account": {"data": [base64.b64encode(raw).decode(), "base64"]}}}}}


def test_subscribe_frames_filter_bytes():
    fr = G.subscribe_frames(4)
    assert len(fr) == 4 and fr[0]["params"][0] == G.gc.PUMP
    f = fr[2]["params"][1]["filters"]
    assert f[0]["memcmp"] == {"offset": 0, "bytes": G.cp.b58encode(G.CURVE_DISC)}
    assert f[1]["memcmp"]["offset"] == 29 and f[1]["memcmp"]["bytes"] == G.cp.b58encode(bytes([2, 0, 0]))
    # a curve with real_token in [2*2^40, 3*2^40) matches byte 29 == 2 and bytes 30..31 == 0
    raw = curve_bytes(3 * 10**14, 80 * 10**9, 2 * 2**40 + 5, 79 * 10**9)
    assert raw[29:32] == bytes([2, 0, 0])


def test_parse_push_and_rows():
    rows = []
    log = G.CurveLog(rows.append, clock=lambda: 1000.0)
    a = curve_bytes(3 * 10**14, 80 * 10**9, 4 * 10**12, 50 * 10**9)
    s, pk, raw = G.parse_push(push(10, "CurveA", a))
    assert (s, pk, raw) == (10, "CurveA", a)
    r1 = log.on_push(s, pk, raw)
    assert r1["rem_sol"] > 0 and not r1["complete"] and "step_sol" not in r1
    assert log.on_push(11, "CurveA", a) is None          # unchanged re-push skipped
    b = curve_bytes(3 * 10**14 - 10**12, 80 * 10**9 + 3 * 10**8, 3 * 10**12, 50.3 * 10**9)
    r2 = log.on_push(12, "CurveA", b)
    assert r2["step_sol"] == 0.3 and r2["rem_sol"] < r1["rem_sol"]
    c = curve_bytes(3 * 10**14 - 4 * 10**12, 85 * 10**9, 0, 85 * 10**9, complete=True)
    r3 = log.on_push(13, "CurveA", c)
    assert r3["complete"] and r3["rem_sol"] == 0
    assert G.parse_push({"method": "other"}) is None
    assert log.on_push(14, "X", b"\x00" * 120) is None   # wrong discriminator


def test_summarize(tmp_path):
    p = tmp_path / "c.jsonl"
    rows = [
        {"t": 0, "slot": 100, "curve": "A", "rem_sol": 1.5, "complete": False},
        {"t": 10, "slot": 120, "curve": "A", "rem_sol": 0.4, "complete": False},
        {"t": 20, "slot": 125, "curve": "A", "rem_sol": 0, "complete": True, "step_sol": 0.41},
        {"t": 30, "slot": 130, "curve": "B", "rem_sol": 1.2, "complete": False},
        {"kind": "mint", "curve": "A", "mint": "Mxx"},
    ]
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    out = []
    G.summarize(str(p), (0.5, 2.0), out=out.append)
    txt = "\n".join(out)
    assert "completed while watched 1" in txt
    assert "within 0.50 SOL of completing: 1 of 1" in txt and "median 5" in txt
    assert "within 2.00 SOL of completing: 1 of 1" in txt and "median 25" in txt
    assert "near but not completed (yet): 1 curves" in txt
