import json
import os

from tradingbot import grad_blocks as gb

C = "9LEnwHyAKRyfWnPEDE9BiYHLEdE8fiWJXgE1UdKKzp9c"
M = "2zos5y3DtDZxzXgDqWxH8CZdUCE5bGE6Q7xXapJp5hYV"


def test_apply_block_unblock_alt_and_idempotent(tmp_path):
    p = str(tmp_path / gb.BLOCK_FILE)
    ch, e = gb.apply(p, "block", C, alt=M, sym="ABC", by="dashboard", now=100)
    assert ch and e[C]["alt"] == M and e[C]["by"] == "dashboard"
    assert gb.apply(p, "block", M)[0] is False              # already blocked by its other address
    assert gb.keymap(gb.load(p))[M]["key"] == C
    ch, e = gb.apply(p, "unblock", M)
    assert ch and e == {} and gb.apply(p, "unblock", C)[0] is False
    try:
        gb.apply(p, "block", "not-an-address")
        assert False
    except ValueError:
        pass


def test_watcher_reload_corrupt_keeps_list_missing_clears(tmp_path):
    logs = []
    w = gb.Watcher(str(tmp_path), log=logs.append, clock=lambda: 5.0)
    assert not w.poll() or w.entries == {}
    gb.apply(w.path, "block", C, alt=M)
    assert w.poll() and w.hit(None, M)["key"] == C and w.hit("x") is None
    with open(w.path, "w") as f:
        f.write("[1,2")                                     # half-written / corrupt
    os.utime(w.path, ns=(1, 1))
    assert not w.poll() and w.hit(C) and "kept" in w.err
    os.remove(w.path)
    assert w.poll() and w.hit(C) is None
    w.heartbeat(force=True)
    act = gb.read_active(str(tmp_path))
    assert act["entries"] == {} and act["pid"] == os.getpid() and act["t"] == 5.0


def test_cli_block_list(tmp_path, capsys):
    assert gb.main(["block", C, "--dir", str(tmp_path), "--sym", "XYZ"]) == 1   # no sniper heartbeat -> warns
    out = capsys.readouterr().out
    assert "done" in out and "has not confirmed" in out
    assert json.load(open(tmp_path / gb.BLOCK_FILE))[C]["sym"] == "XYZ"
    w = gb.Watcher(str(tmp_path), log=lambda s: None)
    w.poll()
    w.heartbeat(force=True)
    assert gb.main(["unblock", C, "--dir", str(tmp_path)]) == 1                 # heartbeat stale-proof: still listed
    assert gb.main(["list", "--dir", str(tmp_path)]) == 0
    assert "0 coin(s)" in capsys.readouterr().out
