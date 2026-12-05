import json
import os

import pytest

from tradingbot import canary_settings as cs
from tradingbot.config import Config


def _cfg(tmp_path):
    return Config(db_path=str(tmp_path / "j.db"))


def test_validate_coerces_types_and_checks_bounds():
    out = cs.validate({"launch_canary_feint": "on", "launch_canary_max_open": "7", "launch_canary_route": "direct",
                       "launch_canary_flat_usd": "5"})
    assert out == {"launch_canary_feint": True, "launch_canary_max_open": 7, "launch_canary_route": "direct",
                   "launch_canary_flat_usd": 5.0}
    with pytest.raises(ValueError):
        cs.validate({"launch_canary_max_open": 999})      # above the bound
    with pytest.raises(ValueError):
        cs.validate({"launch_canary_route": "sideways"})  # not a choice
    with pytest.raises(ValueError):
        cs.validate({"not_a_setting": 1})                 # unknown key


def test_second_probe_can_be_turned_off_from_the_dashboard(tmp_path):
    # 0 turns the second probe off (the engine skips it); the field must accept 0, not reject it as below bounds.
    assert cs.validate({"launch_canary_probe2_usd": 0}) == {"launch_canary_probe2_usd": 0.0}
    cfg = _cfg(tmp_path)
    r = cs.apply(cfg, None, {"launch_canary_probe2_usd": 0})
    assert cfg.launch_canary_probe2_usd == 0.0 and "launch_canary_probe2_usd" in r["changed"]
    with pytest.raises(ValueError):  # negative is still rejected
        cs.validate({"launch_canary_probe2_usd": -1})
    j = cs.trade_journey({"launch_canary_probe": True, "launch_canary_enter": True,
                          "launch_canary_route": "direct", "launch_canary_probe2_usd": 0})
    assert any(s["title"] == "Second probe - off" for s in j["steps"])


def test_apply_sets_live_fields_now_persists_and_flags_restart(tmp_path):
    cfg = _cfg(tmp_path)
    res = cs.apply(cfg, None, {"launch_canary_max_open": 8, "launch_canary_route": "direct",
                               "launch_canary_budget_usd": 200})
    assert cfg.launch_canary_max_open == 8 and cfg.launch_canary_route == "direct" and cfg.launch_canary_budget_usd == 200
    assert "launch_canary_max_open" not in res["restart_needed"]          # live field
    assert set(res["restart_needed"]) == {"launch_canary_route", "launch_canary_budget_usd"}
    assert set(res["changed"]) == {"launch_canary_max_open", "launch_canary_route", "launch_canary_budget_usd"}
    overlay = cs.load_overlay(cfg)
    assert overlay["launch_canary_max_open"] == 8 and overlay["launch_canary_route"] == "direct"


def test_wallet_rotation_is_a_restart_field_and_needs_the_direct_route(tmp_path):
    assert "launch_canary_rotate" in cs.FIELD_BY_KEY and cs.FIELD_BY_KEY["launch_canary_rotate"]["live"] is False
    cfg = _cfg(tmp_path)  # default route is jupiter
    with pytest.raises(ValueError):  # rotation needs the direct route
        cs.apply(cfg, None, {"launch_canary_rotate": True})
    assert cfg.launch_canary_rotate is False
    res = cs.apply(cfg, None, {"launch_canary_rotate": True, "launch_canary_route": "direct"})
    assert cfg.launch_canary_rotate is True
    assert "launch_canary_rotate" in res["restart_needed"]  # executor-bound, takes effect on restart


def test_coherent_rejects_feint_without_the_direct_route(tmp_path):
    cfg = _cfg(tmp_path)  # default route is jupiter
    with pytest.raises(ValueError):
        cs.apply(cfg, None, {"launch_canary_feint": True})
    with pytest.raises(ValueError):
        cs.apply(cfg, None, {"launch_canary_feint_all": True, "launch_canary_route": "direct"})  # feint_all needs feint
    assert cfg.launch_canary_feint is False  # a rejected apply changes nothing


def test_preset_applies_a_coherent_set(tmp_path):
    cfg = _cfg(tmp_path)
    cs.apply(cfg, None, cs.PRESETS["clips"]["values"])
    assert cfg.launch_canary_clips == 5 and cfg.launch_canary_route == "direct" and cfg.launch_canary_flat_usd == 5.0
    cs.apply(cfg, None, cs.PRESETS["feint_measure"]["values"])
    assert cfg.launch_canary_feint and cfg.launch_canary_feint_only and cfg.launch_canary_feint_all
    assert cfg.launch_canary_max_liq_usd == 0.0


def test_two_stage_preset_turns_on_the_entry_with_the_probe(tmp_path):
    cfg = _cfg(tmp_path)
    cs.apply(cfg, None, cs.PRESETS["two_stage"]["values"])
    assert cfg.launch_canary_probe and cfg.launch_canary_enter and cfg.launch_canary_route == "direct"
    assert cfg.launch_canary_entry_usd == 25.0 and cfg.launch_canary_vol_gate and cfg.launch_canary_vol_min_pct == 5.0
    assert cfg.launch_canary_exit_min == 6.0
    assert cfg.launch_canary_climb_check_s == 0.0 and cfg.launch_canary_trail_pct == 30.0  # climb off, 30% trailing stop
    assert cfg.launch_canary_stall_window_s == 20.0  # + the rolling-volatility stall exit (flat-before-pull)
    assert cfg.launch_canary_wallet_gate and cfg.launch_canary_wallet_skip_pct == 50.0  # wallet-pattern selection gate


def test_coherent_rejects_entering_without_the_probe(tmp_path):
    cfg = _cfg(tmp_path)
    cs.apply(cfg, None, {"launch_canary_route": "direct", "launch_canary_probe": True})
    with pytest.raises(ValueError):  # enter needs the probe on; it is off in this change set
        cs.apply(cfg, None, {"launch_canary_enter": True, "launch_canary_probe": False})
    assert cfg.launch_canary_enter is False


def test_coherent_rejects_the_wallet_gate_without_the_entry(tmp_path):
    cfg = _cfg(tmp_path)
    cs.apply(cfg, None, {"launch_canary_route": "direct", "launch_canary_probe": True})
    with pytest.raises(ValueError):  # the wallet gate only runs on the two-stage entry
        cs.apply(cfg, None, {"launch_canary_wallet_gate": True, "launch_canary_enter": False})
    assert cfg.launch_canary_wallet_gate is False


def test_two_stage_lp_preset_and_coherence(tmp_path):
    cfg = _cfg(tmp_path)
    cs.apply(cfg, None, cs.PRESETS["two_stage_lp"]["values"])
    assert cfg.launch_canary_lp_entry and cfg.launch_canary_enter and cfg.launch_canary_route == "direct"
    assert cfg.launch_canary_probe  # the LP entry is the two-stage entry's commit, so the probe is still on
    with pytest.raises(ValueError):  # the LP entry is the commit step — it needs the two-stage entry on
        cs.apply(_cfg(tmp_path), None, {"launch_canary_lp_entry": True, "launch_canary_enter": False})


def test_lp_entry_validation_needs_the_two_stage_entry():
    from tradingbot.config import LIVE_CONFIRM_PHRASE, Config
    with pytest.raises(ValueError, match="LP deposit entry"):  # lp_entry on, enter off
        Config(launch_canary_lp_entry=True, live_confirm=LIVE_CONFIRM_PHRASE).validate()
    # the full two-stage LP combo validates (probes direct, entry LP)
    Config(launch_canary_route="direct", launch_canary_probe=True, launch_canary_enter=True,
           launch_canary_lp_entry=True, live_confirm=LIVE_CONFIRM_PHRASE).validate()


def test_safe_zone_preset_and_coherence(tmp_path):
    cfg = _cfg(tmp_path)
    cs.apply(cfg, None, cs.PRESETS["safe_zone"]["values"])
    assert cfg.launch_canary_safe_zone and cfg.launch_canary_enter and cfg.launch_canary_probe
    assert cfg.launch_canary_reentry is False  # measure first: re-entry money is not committed by the preset
    assert cfg.launch_canary_safe_zone_s == 90.0 and cfg.launch_canary_reentry_watch_s == 120.0
    with pytest.raises(ValueError):  # the hold-probe is part of the two-stage entry
        cs.apply(_cfg(tmp_path), None, {"launch_canary_safe_zone": True, "launch_canary_enter": False})
    with pytest.raises(ValueError):  # re-entry needs the hold-probe on
        cs.apply(_cfg(tmp_path), None, {"launch_canary_reentry": True, "launch_canary_safe_zone": False})


def test_multi_hold_preset_and_coherence(tmp_path):
    cfg = _cfg(tmp_path)
    cs.apply(cfg, None, cs.PRESETS["multi_hold"]["values"])
    assert cfg.launch_canary_safe_zone and cfg.launch_canary_enter and cfg.launch_canary_probe
    assert cfg.launch_canary_hold_schedule == "6:4,6:4,6" and cfg.launch_canary_reentry is False
    with pytest.raises(ValueError):  # a hold schedule drives the safe-zone hold-probe
        cs.apply(_cfg(tmp_path), None, {"launch_canary_hold_schedule": "8:5,8", "launch_canary_safe_zone": False})
    with pytest.raises(ValueError):  # a hold-for duration too
        cs.apply(_cfg(tmp_path), None, {"launch_canary_hold_for_s": 10.0, "launch_canary_safe_zone": False})


def test_coherence_error_carries_the_full_prerequisite_chain(tmp_path):
    # Editing ONLY the hold schedule is rejected, but the error names every prerequisite the dashboard can turn on
    # in one click: safe-zone hold-probe -> Enter -> probe -> direct route.
    cfg = _cfg(tmp_path)
    with pytest.raises(cs.CoherenceError) as exc:
        cs.apply(cfg, None, {"launch_canary_hold_schedule": "6:4,6"})
    err = exc.value
    assert err.needs == {"launch_canary_safe_zone": True, "launch_canary_enter": True,
                         "launch_canary_probe": True, "launch_canary_route": "direct"}
    assert "Safe-zone hold-probe" in err.need_labels and "Route = direct" in err.need_labels
    # Applying the change together with the prerequisites it named succeeds and nothing is lost.
    r = cs.apply(cfg, None, {"launch_canary_hold_schedule": "6:4,6", **err.needs})
    assert cfg.launch_canary_hold_schedule == "6:4,6" and cfg.launch_canary_safe_zone and cfg.launch_canary_route == "direct"
    assert "launch_canary_hold_schedule" in r["changed"]


def test_coherence_error_is_a_value_error_with_an_empty_needs_when_none(tmp_path):
    # A plain coherent apply raises nothing; the resolver returns no prerequisites for an already-coherent state.
    assert cs._resolve_coherence({"launch_canary_probe": True, "launch_canary_route": "direct"}) == ({}, [])
    assert issubclass(cs.CoherenceError, ValueError)


def _titles(j):
    return [s["title"] for s in j["steps"]]


def test_trade_journey_two_stage_entry_lists_the_full_pipeline(tmp_path):
    cfg = _cfg(tmp_path)
    cs.apply(cfg, None, cs.PRESETS["two_stage"]["values"])
    j = cs.trade_journey(cs.current(cfg))
    assert j["mode"] == "Two-stage entry (probe -> enter)"
    t = _titles(j)
    assert t[0] == "Candidate pool" and "1-slot probe" in t and "Volatility gate" in t
    assert "Wallet-pattern gate" in t and "Second 1-slot probe" in t
    assert "Enter (REAL money)" in t and t[-1] == "Limits (every trade)"
    # the two-stage preset holds to pool minute 6 with the trailing stop + stall exit armed
    assert any("Hold to pool minute 6" in x for x in t) and "Trailing stop" in t and "Stall exit" in t
    enter = next(s for s in j["steps"] if s["title"] == "Enter (REAL money)")
    assert "$25" in enter["detail"]


def test_trade_journey_measure_only_modes_stop_before_committing(tmp_path):
    probe = cs.trade_journey({"launch_canary_probe": True, "launch_canary_enter": False,
                              "launch_canary_route": "direct", "launch_canary_probe_usd": 25.0})
    assert probe["mode"] == "1-slot probe (measure only)"
    assert "Stops here - measure only" in _titles(probe)
    assert not any("REAL money" in s["title"] for s in probe["steps"])
    feint = cs.trade_journey({"launch_canary_feint": True, "launch_canary_feint_only": True,
                              "launch_canary_route": "direct"})
    assert feint["mode"] == "Feint (measure only)" and "Stops here - measure only" in _titles(feint)


def test_trade_journey_safe_zone_schedule_and_reentry(tmp_path):
    j = cs.trade_journey({"launch_canary_probe": True, "launch_canary_enter": True, "launch_canary_route": "direct",
                          "launch_canary_safe_zone": True, "launch_canary_hold_schedule": "6:4,6:4,6",
                          "launch_canary_reentry": False})
    sz = next(s for s in j["steps"] if s["title"] == "Safe-zone hold-probe")
    assert "6:4,6:4,6" in sz["detail"]
    reentry = next(s for s in j["steps"] if "Re-entry" in s["title"] or "Re-enter" in s["title"])
    assert reentry["on"] is False  # measure-only until re-entry is on


def test_safe_zone_validation_needs_enter_and_reentry_needs_safe_zone():
    from tradingbot.config import LIVE_CONFIRM_PHRASE, Config
    with pytest.raises(ValueError, match="safe-zone hold-probe"):  # safe_zone on, enter off
        Config(launch_canary_safe_zone=True, live_confirm=LIVE_CONFIRM_PHRASE).validate()
    with pytest.raises(ValueError, match="Re-entry runs after"):   # reentry on, safe_zone off
        Config(launch_canary_reentry=True, live_confirm=LIVE_CONFIRM_PHRASE).validate()
    # the full safe-zone + re-entry combo validates
    Config(launch_canary_route="direct", launch_canary_probe=True, launch_canary_enter=True,
           launch_canary_safe_zone=True, launch_canary_reentry=True, live_confirm=LIVE_CONFIRM_PHRASE).validate()


def test_apply_overlay_is_defensive_at_boot(tmp_path):
    cfg = _cfg(tmp_path)
    with open(cs.settings_path(cfg), "w") as fh:
        json.dump({"launch_canary_max_open": 9, "launch_canary_every_n": 99999999, "bogus": 1}, fh)
    applied = cs.apply_overlay(cfg)
    assert cfg.launch_canary_max_open == 9            # good value applied
    assert "launch_canary_every_n" not in applied     # out-of-bounds skipped, no crash
    assert "bogus" not in applied


def test_reset_clears_the_overlay_and_restores_env_values(tmp_path):
    cfg = _cfg(tmp_path)
    base_open = cfg.launch_canary_max_open
    cs.apply(cfg, None, {"launch_canary_max_open": 11})
    assert os.path.exists(cs.settings_path(cfg))
    cs.reset(cfg)
    assert not os.path.exists(cs.settings_path(cfg)) and cfg.launch_canary_max_open == base_open


def test_menu_has_fields_groups_current_and_presets(tmp_path):
    m = cs.menu(_cfg(tmp_path))
    assert set(m) == {"fields", "groups", "current", "presets"}
    assert all(f["key"] in m["current"] for f in m["fields"])
    assert "clips" in m["presets"] and set(m["presets"]["clips"]) == {"label", "about"}


def test_sz_clips_preset_is_plain_sz_rule_in_five_clips(tmp_path):
    cfg = _cfg(tmp_path)
    res = cs.apply(cfg, None, cs.PRESETS["sz_clips"]["values"])
    assert cfg.launch_canary_clips == 5 and cfg.launch_canary_flat_usd == 5.0 and cfg.launch_canary_route == "direct"
    assert not (cfg.launch_canary_probe or cfg.launch_canary_feint or cfg.launch_canary_enter
                or cfg.launch_canary_safe_zone or cfg.launch_canary_lp_entry)
    assert cfg.launch_canary_max_liq_usd == 0.0 and cfg.launch_canary_exit_min == 6.0
    assert cfg.launch_canary_trail_pct == 0.0 and cfg.launch_canary_max_trades == 30
    assert "launch_canary_priority_fee_sol" in res["restart_needed"]
    journey = cs.trade_journey(cs.current(cfg))
    text = " ".join(st["title"] + " " + st["detail"] for st in journey["steps"])
    assert "5 back-to-back swaps" in text
