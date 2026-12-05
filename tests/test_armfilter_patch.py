"""12-05: armfilter_patch.sh on a dip + longwatch patched prev2 runner: only fires with act10 >= N, move under
--dip-trade-hi and age <= --dip-trade-age reach the executor; every fire is still logged with trade_ok/skip_why."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "deploy" / "box-patches"

RUNNER = '''import argparse, json, os, sys
n = {"fires": 0}
executor = None
arm = None
TRADES = []
class Ex:
    def trade(self, *a): TRADES.append(a)
def main():
    global executor
    ap = argparse.ArgumentParser()
    ap.add_argument("--fire", action="store_true")
    ap.add_argument("--tier", default=1)
    args = ap.parse_args()
    executor = Ex() if args.fire else None
    def writer(s): pass
    def on_fire(sig):
        writer(sig)
    class lc:
        class Consumer:
            def __init__(self, *a, **k): pass
    gate = None
    consumer = lc.Consumer(gate, tier=args.tier, on_fire=on_fire,
                           on_pool=(arm.schedule if arm else None),
                           )
'''
PROBE = '''import os
def f(self,_su,_liq_usd,_sol_res,buy_pos,block_txs,proc_ms,true_net):
        lam = int(min(self.usd, 0.02 * _liq_usd) / _su * 1e9)  # MAX_TRADE_USD (FRONT_USD) capped at 2% of liq
        rec = {"a": 1,
                "buy_pos": buy_pos, "block_txs": block_txs, "proc_ms": proc_ms}
'''
TRIG = "CB = {}\nclass DipTrigger:\n    def __init__(self, on_fire, **k): CB['fire'] = on_fire\n"
FEED = '''AGES = {}
def ws_url_from_env(): return "ws://x"
class DipFeed:
    def __init__(self, *a, **k): pass
    def run(self): pass
    def age_s(self, pool): return AGES.get(pool)
    def add_pool_with(self, f): return f
'''
HARNESS = '''import os, sys
os.environ["HELIUS_API_KEY"] = "x"
sys.argv = ["r", "--dip", "--fire", "--dip-hi", "0.5", "--dip-trade-act10", "6", "--dip-trade-hi", "0.30",
            "--dip-out", "out.jsonl"]
import run_localshred as r, dip_trigger as dt, dip_feed as df
r.main()
base = dict(slot=1, entry_slot=2, exit_slot=5, hold=3, sol=100e9, size_lamports=1, token_mint="m")
for p, age, act, mv in [("A", 100, 6, -0.25), ("B", 300, 9, -0.25), ("C", 100, 5, -0.25), ("D", 100, 8, -0.35),
                        ("E", 100, 10, -0.29)]:
    df.AGES[p] = age
    dt.CB["fire"](dict(base, pool=p, act10=act, move_fire=mv))
print("TRADED", ",".join(t[0] for t in r.TRADES))
'''


def _sh(script, *args, cwd):
    env = dict(os.environ, PY=sys.executable)
    return subprocess.run(["sh", str(P / script), *args], cwd=cwd, env=env, capture_output=True, text=True)


def test_armfilter_trades_only_busy_young_20_30(tmp_path):
    for name, body in {"run_localshred.py": RUNNER, "probe.py": PROBE, "dip_trigger.py": TRIG,
                       "dip_feed.py": FEED, "h.py": HARNESS}.items():
        (tmp_path / name).write_text(body)
    assert _sh("dip_patch.sh", "probe.py", "run_localshred.py", cwd=tmp_path).returncode == 0
    assert _sh("longwatch_patch.sh", "run_localshred.py", cwd=tmp_path).returncode == 0
    assert "patched" in _sh("armfilter_patch.sh", "run_localshred.py", cwd=tmp_path).stdout
    assert "already patched" in _sh("armfilter_patch.sh", "run_localshred.py", cwd=tmp_path).stdout
    out = subprocess.run([sys.executable, "h.py"], cwd=tmp_path, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "TRADED A,E" in out.stdout
    assert "trade filter: act10 >= 6, move < 30% down, age <= 240s" in out.stdout
    recs = {r["pool"]: r for r in map(json.loads, (tmp_path / "out.jsonl").read_text().splitlines())}
    assert {p: r["skip_why"] for p, r in recs.items()} == {"A": "", "B": "age", "C": "act10", "D": "band", "E": ""}


def test_armfilter_refuses_without_longwatch(tmp_path):
    (tmp_path / "run_localshred.py").write_text(RUNNER)
    r = _sh("armfilter_patch.sh", "run_localshred.py", cwd=tmp_path)
    assert r.returncode != 0 and "longwatch_patch.sh is not applied" in r.stderr


CAP_PROBE = '''import os
class P:
    usd = 2.0
    def size(self, _sol_res):
        _su, _liq_usd = 57.0, 1e6
        lam = int(min(self.usd, 0.02 * _liq_usd) / _su * 1e9)  # MAX_TRADE_USD (FRONT_USD) capped at 2% of liq
        return lam
    def rec(self, buy_pos=0, block_txs=0, proc_ms=0, lam=0, true_net=0, _sol_res=0):
        return {"a": 1,
                "buy_pos": buy_pos, "block_txs": block_txs, "proc_ms": proc_ms}
'''


def test_dipcap_caps_the_pool_fraction_buy(tmp_path):
    (tmp_path / "probe.py").write_text(CAP_PROBE)
    (tmp_path / "run_localshred.py").write_text(RUNNER)
    assert _sh("dip_patch.sh", "probe.py", "run_localshred.py", cwd=tmp_path).returncode == 0
    assert "patched" in _sh("dipcap_patch.sh", "probe.py", cwd=tmp_path).stdout
    assert "already patched" in _sh("dipcap_patch.sh", "probe.py", cwd=tmp_path).stdout
    code = ("import os, probe; p = probe.P();"
            "os.environ['SIZE_POOL_FRAC']='0.005'; print(p.size(400e9));"
            "os.environ['DIP_MAX_SOL']='1.5'; print(p.size(400e9)); print(p.size(100e9))")
    out = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    lines = [l for l in out.stdout.split() if l.isdigit()]
    assert lines == [str(int(2e9)), str(int(1.5e9)), str(int(0.5e9))]
