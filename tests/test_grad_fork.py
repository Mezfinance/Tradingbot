"""grad_fork: sequential txs on a LiteSVM copy of fetched accounts (12-17)."""
import pytest

gf = pytest.importorskip("tradingbot.grad_fork")
if not gf.available():  # pragma: no cover
    pytest.skip("no litesvm", allow_module_level=True)

from solders.keypair import Keypair  # noqa: E402
from solders.system_program import TransferParams, transfer  # noqa: E402

SYS = "11111111111111111111111111111111"


def _rpc(a):
    calls = []

    def rpc(m, p):
        calls.append((m, p))
        vals = []
        for k in p[0]:
            if k == str(a):
                vals.append({"lamports": 10 ** 10, "owner": SYS, "data": ["", "base64"], "executable": False,
                             "rentEpoch": 2 ** 64 - 1})
            elif k == SYS:
                vals.append({"lamports": 1, "owner": gf.NATIVE, "data": ["", "base64"], "executable": True})
            else:
                vals.append(None)
        return {"context": {"slot": 400_000_000}, "value": vals}
    return rpc, calls


def test_second_tx_sees_first_tx_state():
    a, b = Keypair().pubkey(), Keypair().pubkey()
    rpc, calls = _rpc(a)
    t1 = [transfer(TransferParams(from_pubkey=a, to_pubkey=b, lamports=5 * 10 ** 9))]
    t2 = [transfer(TransferParams(from_pubkey=b, to_pubkey=a, lamports=10 ** 9))]   # b only funded by t1
    r = gf.run(rpc, str(a), [t1, t2], min_slot=123)
    assert r["ok"] and [x["ok"] for x in r["txs"]] == [True, True] and r["fork_slot"] == 400_000_000
    assert calls[0][1][1]["minContextSlot"] == 123


def test_failure_stops_and_reports():
    a, b = Keypair().pubkey(), Keypair().pubkey()
    rpc, _ = _rpc(a)
    t1 = [transfer(TransferParams(from_pubkey=a, to_pubkey=b, lamports=5 * 10 ** 9))]
    t3 = [transfer(TransferParams(from_pubkey=b, to_pubkey=a, lamports=10 ** 11))]
    r = gf.run(rpc, str(a), [t1, t3, t1])
    assert not r["ok"] and len(r["txs"]) == 2 and r["txs"][1]["err"]
    assert any("insufficient" in ln for ln in r["txs"][1]["logs"])


def test_fund_lamports_tops_up_payer_on_fork_only():
    a, b = Keypair().pubkey(), Keypair().pubkey()
    rpc, _ = _rpc(a)                                     # payer holds 10 SOL
    t = [transfer(TransferParams(from_pubkey=a, to_pubkey=b, lamports=50 * 10 ** 9))]
    assert not gf.run(rpc, str(a), [t])["ok"]
    r = gf.run(rpc, str(a), [t], fund_lamports=60 * 10 ** 9, watch={"pool": str(b)})
    assert r["ok"] and r["funded_to"] == 60 * 10 ** 9
    assert r["pool_existed_before"] is False and r["pool_created"] is True
