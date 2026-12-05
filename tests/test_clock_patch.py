"""12-04: clock_patch.sh applies on a dip-patched prev2 runner, skips on rerun, and the patched runner starts the
clock trigger on the dip feed (stubbed runner, no network needed for the startup lines)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FAKE_PROBE = '''import os
class P:
    def trade(self):
        _liq_usd, _su, _sol_res, true_net, buy_pos, block_txs, proc_ms = 1e4, 100.0, 5e10, 0.0, 0, 0, 0
        lam = int(min(self.usd, 0.02 * _liq_usd) / _su * 1e9)  # MAX_TRADE_USD (FRONT_USD) capped at 2% of liq
        rec = {"x": 1,
                "buy_pos": buy_pos, "block_txs": block_txs, "proc_ms": proc_ms}
        return rec
'''

FAKE_RUNNER = '''import argparse, json, os, sys
class _LC:
    class Consumer:
        def __init__(self, gate, tier=1, on_fire=None, on_pool=None):
            self.on_pool = on_pool
lc = _LC()
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier", type=int, default=1)
    args = ap.parse_args()
    n = {"fires": 0}
    executor = None
    arm = None
    gate = {}
    writer = print
    def on_fire(sig):
        writer(sig)
    consumer = lc.Consumer(gate, tier=args.tier, on_fire=on_fire,
                           on_pool=(arm.schedule if arm else None),
                           )
    print("hook", consumer.on_pool is not None, flush=True)
main()
'''


def _sh(*args, env=None):
    return subprocess.run(["sh", *args], capture_output=True, text=True, env=env)


def test_clock_patch_on_dip_patched_runner(tmp_path):
    probe, runner = tmp_path / "probe.py", tmp_path / "run_localshred.py"
    probe.write_text(FAKE_PROBE)
    runner.write_text(FAKE_RUNNER)
    env = dict(os.environ, PY=sys.executable)
    r = _sh(str(ROOT / "deploy/box-patches/clock_patch.sh"), str(runner), env=env)
    assert r.returncode != 0 and "dip_patch.sh is not applied" in r.stderr + r.stdout
    r = _sh(str(ROOT / "deploy/box-patches/dip_patch.sh"), str(probe), str(runner), env=env)
    assert r.returncode == 0, r.stderr + r.stdout
    r = _sh(str(ROOT / "deploy/box-patches/clock_patch.sh"), str(runner), env=env)
    assert r.returncode == 0 and "patched (backup" in r.stdout, r.stderr + r.stdout
    r = _sh(str(ROOT / "deploy/box-patches/clock_patch.sh"), str(runner), env=env)
    assert "already patched" in r.stdout
    for f in ("dip_trigger.py", "dip_feed.py", "reserve_ws.py", "reserve_tracker.py", "clock_trigger.py"):
        shutil.copy(ROOT / "tradingbot" / f, tmp_path / f)
    shutil.copy(ROOT / "tradingbot" / "data" / "pumpswap.py", tmp_path / "pumpswap.py")
    run_env = dict(os.environ, HELIUS_API_KEY="test", WS_ENDPOINT="ws://127.0.0.1:9", PYTHONPATH="")
    bad = subprocess.run([sys.executable, str(runner), "--clock"], capture_output=True, text=True, cwd=tmp_path,
                         env=run_env)
    assert bad.returncode != 0 and "add --dip" in bad.stderr
    ok = subprocess.run([sys.executable, str(runner), "--dip", "--clock", "--clock-lo", "0.03"], capture_output=True,
                        text=True, cwd=tmp_path, env=run_env, timeout=30)
    assert ok.returncode == 0, ok.stderr
    assert "[clock] ON (measure only, never trades)" in ok.stdout and ">= 3%" in ok.stdout
    assert "[dip] ON" in ok.stdout and "hook True" in ok.stdout
    plain = subprocess.run([sys.executable, str(runner), "--dip"], capture_output=True, text=True, cwd=tmp_path,
                           env=run_env, timeout=30)
    assert plain.returncode == 0 and "[clock]" not in plain.stdout and "[dip] ON" in plain.stdout


def test_longwatch_patch_on_dip_clock_runner(tmp_path):
    """12-04 longwatch_patch.sh: needs dip_patch, applies after clock_patch, skips on rerun, starts with the flags."""
    probe, runner = tmp_path / "probe.py", tmp_path / "run_localshred.py"
    probe.write_text(FAKE_PROBE)
    runner.write_text(FAKE_RUNNER)
    env = dict(os.environ, PY=sys.executable)
    lw = str(ROOT / "deploy/box-patches/longwatch_patch.sh")
    r = _sh(lw, str(runner), env=env)
    assert r.returncode != 0 and "dip_patch.sh is not applied" in r.stderr + r.stdout
    assert _sh(str(ROOT / "deploy/box-patches/dip_patch.sh"), str(probe), str(runner), env=env).returncode == 0
    assert _sh(str(ROOT / "deploy/box-patches/clock_patch.sh"), str(runner), env=env).returncode == 0
    r = _sh(lw, str(runner), env=env)
    assert r.returncode == 0 and "patched (backup" in r.stdout, r.stderr + r.stdout
    assert "already patched" in _sh(lw, str(runner), env=env).stdout
    src = runner.read_text()
    assert 'if executor is not None and f["trade_ok"]:' in src
    for f in ("dip_trigger.py", "dip_feed.py", "reserve_ws.py", "reserve_tracker.py", "clock_trigger.py"):
        shutil.copy(ROOT / "tradingbot" / f, tmp_path / f)
    shutil.copy(ROOT / "tradingbot" / "data" / "pumpswap.py", tmp_path / "pumpswap.py")
    run_env = dict(os.environ, HELIUS_API_KEY="test", WS_ENDPOINT="ws://127.0.0.1:9", PYTHONPATH="")
    ok = subprocess.run([sys.executable, str(runner), "--dip", "--clock", "--dip-ttl", "7200", "--dip-idle", "600",
                         "--dip-max-live", "400"], capture_output=True, text=True, cwd=tmp_path, env=run_env,
                        timeout=30)
    assert ok.returncode == 0, ok.stderr
    assert "[dip] watch: ttl 7200s idle 600s max_live 400, trade only age <= 240s" in ok.stdout


def test_mom_patch_on_longwatch_runner(tmp_path):
    """12-05 mom_patch.sh: needs dip + longwatch, applies after clock, skips on rerun, starts the mom trigger."""
    probe, runner = tmp_path / "probe.py", tmp_path / "run_localshred.py"
    probe.write_text(FAKE_PROBE)
    runner.write_text(FAKE_RUNNER)
    env = dict(os.environ, PY=sys.executable)
    mp = str(ROOT / "deploy/box-patches/mom_patch.sh")
    assert _sh(str(ROOT / "deploy/box-patches/dip_patch.sh"), str(probe), str(runner), env=env).returncode == 0
    r = _sh(mp, str(runner), env=env)
    assert r.returncode != 0 and "longwatch_patch.sh are not applied" in r.stderr + r.stdout
    assert _sh(str(ROOT / "deploy/box-patches/clock_patch.sh"), str(runner), env=env).returncode == 0
    assert _sh(str(ROOT / "deploy/box-patches/longwatch_patch.sh"), str(runner), env=env).returncode == 0
    r = _sh(mp, str(runner), env=env)
    assert r.returncode != 0 and "missing beside the runner" in r.stderr + r.stdout
    for f in ("dip_trigger.py", "dip_feed.py", "reserve_ws.py", "reserve_tracker.py", "clock_trigger.py",
              "mom_trigger.py"):
        shutil.copy(ROOT / "tradingbot" / f, tmp_path / f)
    shutil.copy(ROOT / "tradingbot" / "data" / "pumpswap.py", tmp_path / "pumpswap.py")
    r = _sh(mp, str(runner), env=env)
    assert r.returncode == 0 and "patched (backup" in r.stdout, r.stderr + r.stdout
    assert "already patched" in _sh(mp, str(runner), env=env).stdout
    run_env = dict(os.environ, HELIUS_API_KEY="test", WS_ENDPOINT="ws://127.0.0.1:9", PYTHONPATH="")
    ok = subprocess.run([sys.executable, str(runner), "--dip", "--clock", "--dip-ttl", "7200", "--mom", "1"],
                        capture_output=True, text=True, cwd=tmp_path, env=run_env, timeout=30)
    assert ok.returncode == 0, ok.stderr
    assert "[mom] ON (measure only, never trades): age <= 30s, move10 +5..+20%, holds 20,30,40" in ok.stdout
    assert "[dip] ON" in ok.stdout and "[clock] ON" in ok.stdout
    plain = subprocess.run([sys.executable, str(runner), "--dip"], capture_output=True, text=True, cwd=tmp_path,
                           env=run_env, timeout=30)
    assert plain.returncode == 0 and "[mom]" not in plain.stdout
