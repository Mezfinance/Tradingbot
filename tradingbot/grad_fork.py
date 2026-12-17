"""Local mainnet fork for the graduation sniper's dry run (12-17, Jerome: 'make sure the simulated completion and
migration is working first').

Why: an RPC simulateTransaction runs ONE tx on whatever state that node has. Our complete bundle is two txs
(curve buy, then MigrateV2): simmed alone the crank always says 6006 (curve not complete yet), and simmed joined
in one tx the migration hits MaxInstructionTraceLengthExceeded at CreatePool (64 trace entries per tx). The box
read (12-17 ~20:00) also showed the sim node a few buys behind our WS push (curve 'NOT complete' after our buy =
the node still had the older, larger remainder).

What: copy every account both txs touch from mainnet (one getMultipleAccounts at >= the push slot, so the copy is
never older than the push), load the executables (upgradeable programs from their programdata, BPFLoader2 programs
as is), then run tx 1 and tx 2 one after the other in solders' LiteSVM (sigverify and blockhash check off, no
lookup table needed: LiteSVM takes any size). Reports each tx's result, logs tail, CU, and after the crank whether
the pool exists, its opening vault reserves and the curve's complete flag. Never sends anything.

Program binaries are cached per process (FORK_PROG_TTL_S, default 600 s). Needs solders >= 0.2x with litesvm.
"""
from __future__ import annotations

import base64
import time

UPGRADEABLE = "BPFLoaderUpgradeab1e11111111111111111111111"
LOADER2 = "BPFLoader2111111111111111111111111111111111"
LOADER1 = "BPFLoader1111111111111111111111111111111111"
NATIVE = "NativeLoader1111111111111111111111111111111"
SYSVAR_OWNER = "Sysvar1111111111111111111111111111111111111"
NATIVE_SYSTEM = "11111111111111111111111111111111"
PROG_TTL_S = 600
_PROGS: dict = {}            # program id -> (t, elf bytes)


def available() -> bool:
    try:
        from solders.litesvm import LiteSVM  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def _acct(v):
    from solders.account import Account
    from solders.pubkey import Pubkey
    data = base64.b64decode(v["data"][0]) if v.get("data") else b""
    return Account(lamports=int(v.get("lamports") or 0), data=data, owner=Pubkey.from_string(v["owner"]),
                   executable=bool(v.get("executable")), rent_epoch=min(int(v.get("rentEpoch") or 0), 2 ** 64 - 1))


def _val(obj, name):
    """solders exposes some fields as attributes and some as methods."""
    x = getattr(obj, name, None)
    return x() if callable(x) else x


def _token_amount(acc):
    if acc is None:
        return None
    d = bytes(acc.data)
    return int.from_bytes(d[64:72], "little") if len(d) >= 72 else None


def _fetch(rpc, keys, min_slot=None, tries=8, wait=0.25):
    """getMultipleAccounts in chunks of 100 at processed, at >= min_slot (node lag retry). -> (slot, {key: value})."""
    out, slot = {}, None
    for i in range(0, len(keys), 100):
        chunk = keys[i:i + 100]
        cfg = {"encoding": "base64", "commitment": "processed"}
        if min_slot:
            cfg["minContextSlot"] = int(min_slot)
        r = None
        for _ in range(tries):
            r = rpc("getMultipleAccounts", [chunk, cfg])
            if r:
                break
            time.sleep(wait)
        if not r:
            raise RuntimeError("getMultipleAccounts failed (node below slot %s?)" % min_slot)
        slot = (r.get("context") or {}).get("slot", slot)
        for k, v in zip(chunk, r.get("value") or []):
            out[k] = v
    return slot, out


def _program_elf(rpc, pid, v, now):
    hit = _PROGS.get(pid)
    if hit and now - hit[0] < PROG_TTL_S:
        return hit[1]
    data = base64.b64decode(v["data"][0]) if v.get("data") else b""
    owner = v.get("owner")
    elf = None
    if owner == UPGRADEABLE and len(data) >= 36:
        from solders.pubkey import Pubkey
        pd = str(Pubkey.from_bytes(data[4:36]))
        r = rpc("getAccountInfo", [pd, {"encoding": "base64", "commitment": "confirmed"}]) or {}
        pv = r.get("value")
        if pv and pv.get("data"):
            elf = base64.b64decode(pv["data"][0])[45:]
    elif owner in (LOADER2, LOADER1):
        elf = data
    if elf:
        _PROGS[pid] = (now, elf)
    return elf


def run(rpc, payer: str, txs, min_slot=None, watch=None, clock_ts=None, fund_lamports=None):
    """txs = list of instruction lists, run in order on a fresh fork. watch = {'pool': addr, 'pool_base': addr,
    'pool_quote': addr, 'curve': addr, 'tok': addr} read before the first tx (*_before) and after the last tx.
    fund_lamports (12-17, race fork: the wallet is short of the 5 SOL buy) = the payer holds at least this much ON
    THE FORK ONLY (a local copy, nothing is sent). -> dict (never raises on tx errors)."""
    from solders.clock import Clock
    from solders.hash import Hash
    from solders.litesvm import LiteSVM
    from solders.message import MessageV0
    from solders.pubkey import Pubkey
    from solders.signature import Signature
    from solders.transaction import VersionedTransaction
    t0 = time.time()
    payer_pk = Pubkey.from_string(payer)
    msgs = [MessageV0.try_compile(payer_pk, list(ixs), [], Hash.default()) for ixs in txs]
    keys = []
    for m in msgs:
        for k in m.account_keys:
            s = str(k)
            if s not in keys:
                keys.append(s)
    for k in (watch or {}).values():
        if k and k not in keys:
            keys.append(k)
    slot, accs = _fetch(rpc, keys, min_slot)
    svm = LiteSVM().with_sigverify(False).with_blockhash_check(False).with_transaction_history(0)
    now = time.time()
    progs, missing = [], []
    for k in keys:
        v = accs.get(k)
        if v is None:
            missing.append(k)
            continue
        owner = v.get("owner")
        if owner in (NATIVE, SYSVAR_OWNER):
            continue
        if v.get("executable"):
            elf = _program_elf(rpc, k, v, now)
            if elf:
                svm.add_program(Pubkey.from_string(k), elf)
                progs.append(k)
            continue
        svm.set_account(Pubkey.from_string(k), _acct(v))
    funded = None
    if fund_lamports:
        from solders.account import Account
        pa = svm.get_account(payer_pk)
        have = int(pa.lamports) if pa is not None else 0
        if have < int(fund_lamports):
            svm.set_account(payer_pk, Account(lamports=int(fund_lamports), data=bytes(pa.data) if pa is not None else b"",
                                              owner=pa.owner if pa is not None else Pubkey.from_string(NATIVE_SYSTEM),
                                              executable=False, rent_epoch=0))
            funded = int(fund_lamports)
    if slot:
        svm.warp_to_slot(int(slot))
        c = svm.get_clock()
        svm.set_clock(Clock(int(slot), c.epoch_start_timestamp, int(slot) // 432_000, int(slot) // 432_000 + 1,
                            int(clock_ts or time.time())))
    out = {"fork_slot": slot, "min_slot": min_slot, "n_accounts": len(keys), "programs": len(progs),
           "missing": len(missing), "txs": [], "funded_to": funded}
    _read(svm, watch or {}, out, "_before")
    ok_all = True
    for i, m in enumerate(msgs):
        mm = MessageV0.try_compile(payer_pk, list(txs[i]), [], svm.latest_blockhash())
        tx = VersionedTransaction.populate(mm, [Signature.default()] * mm.header.num_required_signatures)
        r = svm.send_transaction(tx)
        failed = type(r).__name__ == "FailedTransactionMetadata"
        meta = _val(r, "meta") if failed else r
        logs = list(_val(meta, "logs") or [])
        err = _val(r, "err") if failed else None
        row = {"ok": err is None, "err": str(err)[:160] if err is not None else None,
               "cu": _val(meta, "compute_units_consumed"),
               "logs": [ln[:160] for ln in logs if any(w in ln.lower() for w in (
                   "error", "failed", "complete", "already", "exceed", "insufficient"))][:6] or
               [ln[:160] for ln in logs[-3:]]}
        out["txs"].append(row)
        if err is not None:
            ok_all = False
            break
    out["ok"] = ok_all
    _read(svm, watch or {}, out, "")
    out["ms"] = round(1000 * (time.time() - t0), 1)
    return out


def _read(svm, w, out, sfx):
    """Watched accounts on the fork: pool exists (key pool_created after the run, pool_existed before), token
    amounts, curve complete flag + real tokens left."""
    from solders.pubkey import Pubkey
    if w.get("pool"):
        out["pool_created" if not sfx else "pool_existed" + sfx] = \
            svm.get_account(Pubkey.from_string(w["pool"])) is not None
    for name in ("pool_base", "pool_quote", "tok"):
        if w.get(name):
            out[name + sfx] = _token_amount(svm.get_account(Pubkey.from_string(w[name])))
    if w.get("curve"):
        ca = svm.get_account(Pubkey.from_string(w["curve"]))
        d = bytes(ca.data) if ca is not None else b""
        out["curve_complete" + sfx] = bool(d[48]) if len(d) > 48 else None
        out["curve_left" + sfx] = int.from_bytes(d[24:32], "little") if len(d) >= 32 else None
