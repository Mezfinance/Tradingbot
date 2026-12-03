"""12-03: the momentum studies (--multibuy / --creation / --slot0) run with the pull guard + artifact drop."""
import json
import pytest
from tradingbot import flurry_study as fl
from tests.test_flurry_study import _cre_front


@pytest.mark.parametrize("mode", ["--multibuy", "--creation", "--slot0"])
def test_momentum_modes_turn_the_pull_guard_on(tmp_path, capsys, mode):
    from tradingbot import cli
    p = tmp_path / "flows.jsonl"
    p.write_text("".join(json.dumps({"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": float(i),
                                     "rec": _cre_front(i)}) + "\n" for i in range(6)))
    saved = {k: v for k, v in vars(fl).items() if k.isupper() and not callable(v)}
    try:
        cli.main(["flurry-study", "--flows", str(p), mode, "--min-sol-res", "20"])
        assert fl.PULL_GUARD and fl.DROP_ARTIFACTS
        assert "pull guard ON" in capsys.readouterr().out
    finally:
        for k, v in saved.items():
            setattr(fl, k, v)
