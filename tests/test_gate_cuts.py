"""--gate-cuts: custom top-% cells for the front-run gate tables (12-03)."""
from tradingbot import flurry_study as fl
from tests.test_flurry_study import _cre_front


def test_frontrun_uses_custom_gate_cuts():
    saved = (fl.USE_VQ, fl.FRONT_GATE_PCTS)
    try:
        fl.USE_VQ = False
        fl.FRONT_GATE_PCTS = tuple(sorted(round(100.0 - x, 4) for x in (1, 0.5, 0.1)))
        metas = [{"pool": "P%d" % i, "token_mint": "M%d" % i, "create_ts": float(i)} for i in range(6)]
        have = {"P%d" % i: _cre_front(i) for i in range(6)}
        out = fl.frontrun(have, metas, move=0.30, cost=0.01)
        pcts = [r["pct"] for r in out["logit_gate_precursor"]["rows"]]
        assert pcts == [99.0, 99.5, 99.9]
        txt = fl.render_frontrun(out)
        assert "top 0.1% (n" in txt and "top 20% (n" not in txt
    finally:
        fl.USE_VQ, fl.FRONT_GATE_PCTS = saved


def test_cli_help_lists_gate_cuts(capsys):
    from tradingbot import cli
    try:
        cli.main(["flurry-study", "--help"])
    except SystemExit:
        pass
    assert "--gate-cuts" in capsys.readouterr().out
