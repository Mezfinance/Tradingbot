"""research/deepdip/fetch_flows.py: vault detection by token account, cp/cl, LP rows, and that its output feeds
absmove_lead's dip collector unchanged."""
import importlib.util
import json
import pathlib

from tradingbot import absmove_lead as al
from tradingbot import flurry_study as fl

_P = pathlib.Path(__file__).resolve().parents[1] / "research" / "deepdip" / "fetch_flows.py"
_spec = importlib.util.spec_from_file_location("deepdip_fetch_flows", _P)
ff = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ff)

MEME, SOL, AUTH = "MEME", ff.SOL_MINT, "SharedAuth"


def _tb(i, mint, owner, amt):
    return {"accountIndex": i, "mint": mint, "owner": owner, "uiTokenAmount": {"uiAmountString": str(amt)}}


def _tx(slot, payer, pre, post, bt=1000, other=None):
    """pre/post: (meme_vault, sol_vault); other = a second pool's vaults under the same owner, (pre, post) pairs."""
    keys = [payer, "pool", "vM", "vS", "user_ata", "vM2", "vS2"]
    pb = [_tb(2, MEME, AUTH, pre[0]), _tb(3, SOL, AUTH, pre[1]), _tb(4, MEME, payer, 100)]
    qb = [_tb(2, MEME, AUTH, post[0]), _tb(3, SOL, AUTH, post[1]), _tb(4, MEME, payer, 100 + pre[0] - post[0])]
    if other:
        pb += [_tb(5, MEME, AUTH, other[0][0]), _tb(6, SOL, AUTH, other[0][1])]
        qb += [_tb(5, MEME, AUTH, other[1][0]), _tb(6, SOL, AUTH, other[1][1])]
    return {"slot": slot, "blockTime": bt + slot * 0.4,
            "transaction": {"message": {"accountKeys": keys}},
            "meta": {"err": None, "preTokenBalances": pb, "postTokenBalances": qb}}


def _cp_path(prices_slots, m=1e6, s=100.0):
    """Constant-product txs (no fee) moving the pool so its mid is the given multiple of the start at each slot."""
    k, txs, x = m * s, [], m
    for slot, mult in prices_slots:
        y_target = (k * mult * (s / m)) ** 0.5               # mid = y/x = y^2/k
        y0, x0 = k / x, x
        x = k / y_target
        txs.append(_tx(slot, f"w{slot}", (x0, y0), (x, k / x),
                       other=((5e5, 50.0), (5e5 + (slot % 5 == 0), 50.0 - (slot % 5 == 0) * 1e-4))))
    return txs


def test_vaults_by_account_not_owner():
    # a second pool of the same meme under the same authority, routed through in some txs, is not mixed in
    txs = _cp_path([(i, 1.0 + 0.01 * (i % 2)) for i in range(1, 30)])
    assert ff.detect_vaults(txs, MEME) == ("vM", "vS", SOL)


def test_cp_pool_and_dip_reaches_absmove():
    # quiet busy pool, a 25% single-slot drop at slot 40, recovery after
    path = [(i, 1.0 + 0.002 * (i % 2)) for i in range(20, 40)] + [(40, 0.75), (41, 0.76), (42, 0.80), (43, 0.82)]
    path += [(i, 0.82 + 0.001 * (i % 2)) for i in range(44, 60)]
    txs = _cp_path(path)
    p = {"pool": "pool", "mint": MEME, "dex": "raydium", "create_ts": 900.0, "liq60": 3e4, "windows": [[0, 9e9]]}

    class R:
        credits = 0

        def page(self, *a):
            return {"data": txs, "paginationToken": None}
    rec, note = ff.fetch_pool(R(), p, lambda ts: 67.0, 30, 0.3)
    assert rec["kind"] == "cp" and rec["quote"] == "SOL", note
    assert abs(rec["fee_est"]) < 0.02
    have = {"pool": rec["rec"]}
    metas = [{"pool": "pool", "token_mint": MEME, "create_ts": 900.0}]
    saved = (fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES)
    try:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = True, True, 20.0
        ev = al.collect_dips(have, metas, 0.2, 0.3, (2, 3), 0.01)
    finally:
        fl.PULL_GUARD, fl.DROP_ARTIFACTS, fl.MIN_SOL_RES = saved
    assert len(ev) == 1
    r3 = ev[0]["res"][3][0]
    assert abs(r3 - (0.82 / 0.75 - 1 - 0.01)) < 1e-3          # entry = front of N+1 (end of N), exit end of N+3
    assert ev[0]["act"][10] == 10


def test_small_withdrawal_is_not_a_pull_big_one_is():
    raw = [(0, 1, "a", -10.0, 1.0, 990.0, 101.0, 1000.0, 100.0),          # buy
           (1, 2, "lp", -50.0, -5.0, 940.0, 96.0, 990.0, 101.0),          # 5% withdrawal
           (2, 3, "lp", -500.0, -60.0, 440.0, 36.0, 940.0, 96.0)]         # 62% withdrawal
    rows = ff.build_rows(raw, "cp", 0.3)
    assert rows[1][3:5] == [0.0, 0.0]
    assert fl.classify(rows[2][3], rows[2][4]) == "pull"


def test_cl_pool_priced_by_swap():
    # vault ratio unrelated to the swap price: classified cl, price = last swap price, SOL = real vault
    raw = [(i, i, "a", -1.0, 0.5 * (1 + 0.01 * i), 5000.0 - i, 10.0 + i, 5001.0 - i, 9.5 + i) for i in range(1, 20)]
    kind, fee = ff.classify_pool(raw)
    assert kind == "cl" and fee is None
    rows = ff.build_rows(raw, kind, 0.3)
    last = rows[-1]
    assert abs(last[6] / last[5] - 0.5 * 1.19) < 1e-6 and last[6] == round(10.0 + 19, 9)


def test_dip_windows_merge():
    c = [[1000, 1, 1, 0.75, 1, 0], [1300, 1, 1, 0.7, 1, 0], [9000, 1, 1, 0.95, 1, 0]]
    assert ff.dip_windows(c, 600, 600) == [[400, 2200]]
    json.dumps(c)
