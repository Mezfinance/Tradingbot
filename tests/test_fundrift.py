"""Offline check of research/flushfade/fundrift.py: a synthetic coin whose price drops 1% in the 5 minutes before
each positive-funding settlement (and bounces after) must show a positive WITH-d path and pass the grid."""
import gzip
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "flushfade"))
import fundrift as F  # noqa: E402

T0 = 1_760_000_000 // 28800 * 28800


def test_study_finds_planted_drift(tmp_path, capsys):
    d = tmp_path
    (d / "bars").mkdir()
    n_set = 60
    sets = [T0 + 28800 * i for i in range(1, n_set + 1)]
    sset = set(sets)
    rows = []
    for k in range(0, 28800 * (n_set + 1) // 60):
        t = T0 + k * 60
        nxt = min((s for s in sets if s >= t), default=None)
        px = 100.0
        if nxt is not None and 0 < nxt - t <= 300:
            px = 100.0 * (1 - 0.002 * (300 - (nxt - t)) / 60)  # falls into T
        rows.append((t, px, px, px, px, 50000.0))
    with gzip.open(d / "bars" / "XUSDT.csv.gz", "wt") as f:
        for r in rows:
            f.write("%d,%.10g,%.10g,%.10g,%.10g,%.6g\n" % r)
    json.dump({"XUSDT": [[t, 0.003] for t in sets]}, open(d / "funding.json", "w"))
    json.dump([{"symbol": "XUSDT"}], open(d / "universe.json", "w"))
    assert sset
    F.main(["study", "--dir", str(d), "--min-n", "20", "--top", "400"])
    out = capsys.readouterr().out
    assert "60 settlements" in out
    assert "PART 4: cells with 90% low end > 0 AND both halves > 0:" in out
    grid = out.split("PART 2")[1].split("PART 3")[0]
    row = [l for l in grid.splitlines() if "|f|>=0.1  WITH    -5->  -1" in l][0]
    assert "win 100%" in row  # short at T-5, cover T-1 rides the planted drop
    bounce = [l for l in grid.splitlines() if "|f|>=0.1  AGNST   -1->  +0" in l][0]
    assert "win 100%" in bounce  # long at T-1, out at T rides the bounce


def test_pull_copies_from_http(tmp_path):
    import functools
    import http.server
    import threading
    src = tmp_path / "src"
    (src / "bars").mkdir(parents=True)
    (src / "flush.py").write_text("x = 1\n")
    (src / "universe.json").write_text(json.dumps([{"symbol": "AUSDT"}, {"symbol": "BUSDT"}]))
    (src / "books.json").write_text("{}")
    (src / "bars" / "AUSDT.csv.gz").write_bytes(b"abc")
    h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(src))
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), h)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        dst = tmp_path / "dst"
        assert F.main(["pull", "--dir", str(dst), "--src", f"http://127.0.0.1:{srv.server_port}/"]) == 0
    finally:
        srv.shutdown()
    assert (dst / "bars" / "AUSDT.csv.gz").read_bytes() == b"abc"
    assert not (dst / "bars" / "BUSDT.csv.gz").exists()
    assert (dst / "flush.py").exists()
