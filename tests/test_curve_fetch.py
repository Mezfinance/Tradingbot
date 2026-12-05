"""research/curvedip/fetch_curve.py: pump.fun curve maths from the ATA balance, lamport check, fee measure, stop at
completion, and that both flows files feed absmove_lead's dip collector unchanged."""
import importlib.util
import pathlib

from tradingbot import absmove_lead as al
from tradingbot import flurry_study as fl

_P = pathlib.Path(__file__).resolve().parents[1] / "research" / "curvedip" / "fetch_curve.py"
_spec = importlib.util.spec_from_file_location("curvedip_fetch_curve", _P)
fc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fc)

MEME, POOL = "MEMEpump", "curve1"


def _tb(i, owner, amt):
    return {"accountIndex": i, "mint": MEME, "owner": owner, "uiTokenAmount": {"uiAmountString": repr(amt)}}


def _tx(slot, a0, a1, fee=0.012, lam_scale=1.0):
    _, _, r0 = fc.curve_state(a0)
    _, _, r1 = fc.curve_state(a1)
    dq = r1 - r0
    payer_d = -dq * (1 + fee) if dq > 0 else -dq * (1 - fee)
    keys = [f"w{slot}", POOL, "ata", "user_ata", fc.PUMP_PROGRAM]
    pre = [10_000_000_000, 2_000_000_000, 0, 0, 0]
    post = [pre[0] + int(round(payer_d * 1e9)) - 5000, pre[1] + int(round(dq * lam_scale * 1e9)), 0, 0, 0]
    return {"slot": slot, "blockTime": 1000 + slot * 0.4,
            "transaction": {"message": {"accountKeys": keys}},
            "meta": {"err": None, "fee": 5000, "preBalances": pre, "postBalances": post,
                     "preTokenBalances": [_tb(2, POOL, a0), _tb(3, f"w{slot}", 5.0)],
                     "postTokenBalances": [_tb(2, POOL, a1), _tb(3, f"w{slot}", 5.0 + a0 - a1)]}}


def _ata_for(price):
    return (fc.K / price) ** 0.5 - fc.OFFSET_UI


def _path(mults, real0=40.0, **kw):
    vs0 = real0 + fc.V_SOL0
    p0 = vs0 / (fc.K / vs0)
    a, txs = fc.K / vs0 - fc.OFFSET_UI, []
    for slot, m in mults:
        a1 = _ata_for(p0 * m)
        txs.append(_tx(slot, a, a1, **kw))
        a = a1
    return txs


def test_curve_state_launch_and_completion():
    vt, vs, rs = fc.curve_state(1_000_000_000.0)
    assert abs(vt - 1_073_000_000) < 1e-3 and abs(vs - 30) < 1e-9 and abs(rs) < 1e-9
    _, vs, rs = fc.curve_state(fc.RESERVE_UI)             # real token 0: complete, ~85 real SOL
    assert 84 < rs < 86


def test_dip_reaches_absmove_both_bases():
    path = [(i, 1.0 + 0.002 * (i % 2)) for i in range(20, 40)] + [(40, 0.75), (41, 0.76), (42, 0.80), (43, 0.82)]
    path += [(i, 0.82 + 0.001 * (i % 2)) for i in range(44, 60)]
    txs = _path(path)
    p = {"pool": POOL, "mint": MEME, "create_ts": 900.0, "windows": [[0, 9e9]]}

    class R:
        credits = 0

        def page(self, *a):
            return {"data": txs, "paginationToken": None}
    rv, rr, note = fc.fetch_pool(R(), p, 30)
    assert rv and rr, note
    assert abs(rv["fee_buy"] - 0.012) < 1e-3 and abs(rv["fee_sell"] - 0.012) < 1e-3
    assert rv["lam_bad"] == 0 and not rv["complete"]
    for t_v, t_r in zip(rv["rec"]["txs"], rr["rec"]["txs"]):   # same price on both bases
        assert abs(t_v[6] / t_v[5] - t_r[6] / t_r[5]) < 1e-9 * (t_v[6] / t_v[5])
        assert abs(t_v[6] - t_r[6] - 30) < 1e-6
    metas = [{"pool": POOL, "token_mint": MEME, "create_ts": 900.0}]
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        for rec, floor in ((rr, 20.0), (rv, 50.0)):
            fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, floor
            ev = al.collect_dips({POOL: rec["rec"]}, metas, 0.2, 0.3, (2, 3), 0.01)
            assert len(ev) == 1, rec["basis"]
            assert abs(ev[0]["res"][3][0] - (0.82 / 0.75 - 1 - 0.01)) < 1e-3
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved


def test_other_curve_constants_skipped():
    txs = _path([(i, 1.0 + 0.01 * i) for i in range(1, 20)], lam_scale=1.2)

    class R:
        credits = 0

        def page(self, *a):
            return {"data": txs, "paginationToken": None}
    rv, rr, note = fc.fetch_pool(R(), {"pool": POOL, "mint": MEME, "create_ts": 900.0, "windows": [[0, 9e9]]}, 30)
    assert rv is None and "params differ" in note


def test_rows_stop_at_completion():
    a_end = fc.RESERVE_UI
    vs0 = 80 + 30
    a0 = fc.K / vs0 - fc.OFFSET_UI
    txs = [_tx(1, a0, a0 - 1e6), _tx(2, a0 - 1e6, a0 - 2e6), _tx(3, a0 - 2e6, a_end), _tx(4, a_end, 0.0)]
    raws = [fc.tx_raw(t, POOL, MEME, 900.0) for t in txs]
    virt, real, st = fc.build(raws)
    assert len(virt) == 2 and st["complete"]
