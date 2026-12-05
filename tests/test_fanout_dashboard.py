"""Dashboard control of the 10-wallet sz fan-out canary (12-05): executor status + recover-to-canary-wallet, the
panel's readiness/status endpoint, the halted-only recover and the dashboard restart."""
from __future__ import annotations

import time

from tests.test_rotating_fanout import FakeKp, FakeProv, Sub
from tradingbot import dashboard as dash
from tradingbot import model_book as mb
from tradingbot.config import Config
from tradingbot.engine import CANARY_HALT
from tradingbot.execution import rotating
from tradingbot.execution.rotating import FreshFanoutExecutor
from tradingbot.journal import Journal


def _ex(n=3):
    prov, reserve = FakeProv(), FakeKp()
    ex = FreshFanoutExecutor(lambda k: Sub(), reserve, prov, n=n, new_keypair=FakeKp, vault=lambda k: None)
    return ex, prov, reserve


def test_status_lists_addresses_and_events_only():
    ex, _, reserve = _ex()
    assert ex.buy("M", 3.0, 0.01).ok
    st = ex.status()
    assert st["n"] == 3 and st["funded"] and st["open"] == ["M"] and st["reserve"] == reserve.pubkey()
    assert len(st["wallets"]) == 3 and all(isinstance(w, str) for w in st["wallets"])
    kinds = [e["kind"] for e in st["events"]]
    assert "fund" in kinds and "buy" in kinds


def test_recover_refused_while_open_then_sweeps_to_canary_wallet():
    ex, prov, reserve = _ex()
    f = ex.buy("M", 3.0, 0.01)
    assert not ex.recover()["ok"]  # an open fan-out position blocks it
    ex.sell("M", f.qty, 0.01)
    for _ in range(200):  # let the background rollover finish
        if ex.batches == 1 and ex._funded and not ex._prep_lock.locked():
            break
        time.sleep(0.01)
    res = ex.recover()
    assert res["ok"] and not ex._funded
    swept_to_reserve = {frm for frm, to in prov.swept if to == reserve.pubkey()}
    assert {k.pubkey() for k in ex.keys} | {ex.treasury.pubkey()} <= swept_to_reserve
    assert ex.buy("N", 3.0, 0.01).ok  # next buy re-funds from the canary wallet


def _cfg(tmp_path, **kw):
    return Config(db_path=str(tmp_path / "tb.db"), **kw)


def test_fanout_status_flags_restart_needed_and_preset_diffs(tmp_path, monkeypatch):
    monkeypatch.setattr(rotating, "ACTIVE_FRESH", None)
    dash._FANOUT_BAL.update(ts=0.0, key=None, sol={})
    cfg = _cfg(tmp_path)
    j = Journal(cfg.db_path)
    out = dash.fanout_status(cfg, j, rpc=lambda m, p: {"value": []})
    assert not out["running"] and out["preset_diffs"] and not out["ready"]
    labels = {c["label"]: c["ok"] for c in out["checks"]}
    assert labels["Running engine trades the fresh-wallet fan-out"] is False


def test_fanout_status_with_running_executor(tmp_path, monkeypatch):
    ex, _, reserve = _ex(n=10)
    monkeypatch.setattr(rotating, "ACTIVE_FRESH", ex)
    dash._FANOUT_BAL.update(ts=0.0, key=None, sol={})
    cfg = _cfg(tmp_path, launch_canary_fanout=10)
    j = Journal(cfg.db_path)

    def rpc(method, params):
        return {"value": [{"lamports": 1_000_000_000} for _ in params[0]]}
    out = dash.fanout_status(cfg, j, rpc=rpc)
    assert out["running"] and out["batch"]["n"] == 10 and len(out["batch"]["wallets"]) == 10
    assert abs(out["batch_sol"] - 11.0) < 1e-6  # treasury + 10 wallets at 1 SOL each
    labels = {c["label"]: c["ok"] for c in out["checks"]}
    assert labels["Running engine trades the fresh-wallet fan-out"] is True
    assert "keys" not in out["batch"]


def test_recover_endpoint_needs_halt_and_no_open_position(tmp_path, monkeypatch):
    ex, prov, reserve = _ex()
    monkeypatch.setattr(rotating, "ACTIVE_FRESH", ex)
    cfg = _cfg(tmp_path)
    j = Journal(cfg.db_path)
    assert not dash.fanout_recover(cfg, j)["started"]  # canary not halted
    j.set_state(CANARY_HALT, "1")
    res = dash.fanout_recover(cfg, j)
    assert res["started"]
    dash._FANOUT_RECOVER["thread"].join(5)
    assert dash._FANOUT_RECOVER["result"]["ok"]
    assert any(to == reserve.pubkey() for _, to in prov.swept)


def test_restart_needs_confirm_halts_and_exits(tmp_path):
    import pytest
    cfg = _cfg(tmp_path)
    j = Journal(cfg.db_path)
    with pytest.raises(ValueError):
        dash.bot_restart(j, "yes")
    codes = []
    res = dash.bot_restart(j, "RESTART", exit_fn=codes.append, delay=0.0)
    assert res["started"] and j.get_state(CANARY_HALT)
    for _ in range(100):
        if codes:
            break
        time.sleep(0.01)
    assert codes == [1]


def test_restart_refused_with_open_canary_position(tmp_path):
    cfg = _cfg(tmp_path)
    j = Journal(cfg.db_path)
    j.execute("INSERT INTO positions (token, symbol, entry_price, qty, initial_qty, cost_usd, opened_at, strategy) "
              "VALUES ('M','M',1,1,1,10,?,?)", (time.time(), mb.CANARY4))
    codes = []
    assert not dash.bot_restart(j, "RESTART", exit_fn=codes.append, delay=0.0)["started"] and codes == []


def test_bad_canary_env_boots_with_canary_off(monkeypatch):
    """12-05: a stale TB_LAUNCH_CANARY_CLIPS secret beside fan-out crash-looped the machine. Boot fails closed now."""
    for k, v in {"TB_LAUNCH_CANARY": "1", "TB_LIVE_CONFIRM": "I_ACCEPT_TOTAL_LOSS_RISK",
                 "TB_LAUNCH_CANARY_ROUTE": "direct", "TB_LAUNCH_CANARY_ROTATE": "1", "TB_LAUNCH_CANARY_FANOUT": "10",
                 "TB_LAUNCH_CANARY_CLIPS": "5", "TB_WATCH_POLL_S": "77"}.items():
        monkeypatch.setenv(k, v)
    cfg = Config.from_env()
    assert "clips" in cfg.canary_config_error
    assert not cfg.launch_canary and cfg.launch_canary_fanout == 1 and cfg.launch_canary_clips == 1
    assert not cfg.launch_canary_rotate and cfg.watch_poll_s == 77  # other settings still applied


def test_non_canary_error_still_stops_boot(monkeypatch):
    import pytest
    monkeypatch.setenv("TB_MODE", "live")
    monkeypatch.delenv("TB_LIVE_CONFIRM", raising=False)
    with pytest.raises(ValueError):
        Config.from_env()


def test_panel_pnl_is_proceeds_minus_cost(tmp_path, monkeypatch):
    """positions.realized_usd holds sale proceeds; the panel must show proceeds - cost (12-05 bug: showed proceeds)."""
    monkeypatch.setattr(rotating, "ACTIVE_FRESH", None)
    cfg = _cfg(tmp_path)
    j = Journal(cfg.db_path)
    now = time.time()
    for cost, proceeds in ((10.04, 10.17), (25.04, -0.04)):
        j.execute("INSERT INTO positions (token, symbol, entry_price, qty, initial_qty, cost_usd, opened_at, closed_at, "
                  "realized_usd, exit_reason, strategy) VALUES ('M','M',1,0,1,?,?,?,?,'pool_age_exit',?)",
                  (cost, now, now, proceeds, mb.CANARY4))
    out = dash.fanout_status(cfg, j, rpc=lambda m, p: {"value": []})
    assert sorted(t["pnl_usd"] for t in out["trades"]) == [-25.08, 0.13]
    assert abs(out["run"]["pnl"] - (-24.95)) < 1e-6


def test_round_trip_gate_funds_the_batch_and_simulates_one_part():
    """12-05 05:32: the engine's direct-route gate ran on an unfunded fresh batch (0 SOL) -> sim failed -> every pick
    skipped as 'no direct route (pool unreadable)'. The gate now funds the batch first and simulates usd/n."""
    seen = []

    class RtSub(Sub):
        def round_trip(self, token, usd):
            seen.append((ex._funded, usd))
            return (1.0, "ok")

    prov, reserve = FakeProv(), FakeKp()
    ex = FreshFanoutExecutor(lambda k: RtSub(), reserve, prov, n=10, new_keypair=FakeKp, vault=lambda k: None)
    assert not ex._funded
    assert ex.round_trip("M", 10.0) == (1.0, "ok")
    assert seen == [(True, 1.0)]
    assert ex.buy("M", 10.0, 0.01).ok  # funded batch reused, no second funding
    assert sum(1 for e in ex.events if e["kind"] == "fund") == 1
