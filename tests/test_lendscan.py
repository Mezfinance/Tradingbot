"""Offline check of research/carry/lendscan.py on cached fake DefiLlama replies."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "carry"))
import lendscan as L  # noqa: E402


def test_lendscan_finds_lending_pools(tmp_path, capsys):
    pools = {"data": [
        {"pool": "p1", "chain": "Ethereum", "project": "euler-v2", "symbol": "EUL", "tvlUsd": 250000},
        {"pool": "p2", "chain": "Berachain", "project": "dolomite", "symbol": "WBERA", "tvlUsd": 90000},
        {"pool": "p3", "chain": "Ethereum", "project": "uniswap-v3", "symbol": "MEME-WETH", "tvlUsd": 5e6},
        {"pool": "p4", "chain": "Ethereum", "project": "uniswap-v3", "symbol": "MEME", "tvlUsd": 5e6}]}
    protos = [{"slug": "euler-v2", "category": "Lending"}, {"slug": "dolomite", "category": "Lending"},
              {"slug": "uniswap-v3", "category": "Dexs"}]
    for n, j in (("llama_pools.json", pools), ("llama_protocols.json", protos), ("llama_lendborrow.json", [
            {"pool": "p1", "totalBorrowUsd": 40000, "apyBaseBorrow": 6.5, "borrowable": True}])):
        json.dump(j, open(tmp_path / n, "w"))
    assert L.main(["--out", str(tmp_path), "--coins", "EUL,BERA,MEME"]) == 0
    out = capsys.readouterr().out
    eul = [l for l in out.splitlines() if l.startswith("EUL ")][0]
    assert "250,000" in eul and "40,000" in eul and "6.5%" in eul
    assert "Berachain/dolomite" in [l for l in out.splitlines() if l.startswith("BERA ")][0]
    meme = [l for l in out.splitlines() if l.startswith("MEME ")][0]
    assert meme.split()[1] == "0"
