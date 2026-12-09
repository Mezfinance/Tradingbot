"""Vault mode: the live short book trades for an MZF Protocol strategy vault (ADR 0014/0015 in mzf-protocol).
REAL MONEY when armed.

The vault (`MZFStrategyVault` on Base) holds depositors' USDC and a claim on the Bybit account. This module is the
off-chain half. One pass every `vault_report_s`:

  1. read the vault (idle, in transit, queued exits) and the Bybit account (unified equity, funding wallet, open
     shorts, their order books);
  2. mark the account conservatively: equity minus what closing every short now would cost (ask above mark, taker
     fee, sqrt impact on 24 h turnover, capped at 5%);
  3. mark venue sends that Bybit has credited (`landedOut`), matched by deposit tx hash, read AFTER the balances so a
     credit between the two reads can only make the NAV low, never high;
  4. if queued exits need more USDC than the vault holds or has on its way, withdraw free USDC from Bybit to the
     vault (never touches margin of open shorts), take it off the NAV and book it as `newInbound`;
  5. `reportNav(nav, landedOut, newInbound, asOf)`, then `settle` queued exits if the vault can pay, then
     `sendToVenue` any free idle USDC to the Bybit deposit address.

The live mirror (shortbook/live.py) then sizes each short at 10% of vault NAV net of queued exits, Bybit only, no
per-trade dollar cap, capped at `live_oi_cap_pct` of Bybit open interest.

Modes: `vault=1` runs DRY unless SB_VAULT_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK: it reads everything it can and logs and
journals what it would report, withdraw and send; no transaction, no withdrawal.

Keys (env only, never in the repo):
  VAULT_REPORTER_KEY  hot key holding NAV_REPORTER on the vault (also pays gas for settle);
  VAULT_OPERATOR_KEY  hot key holding STRATEGY_OPERATOR (sendToVenue only goes to timelock-whitelisted venues);
  BYBIT_WD_API_KEY / BYBIT_WD_API_SECRET  a Bybit key with transfer + withdrawal permission only, IP allow-listed,
      with the vault address as the only whitelisted withdrawal address. The trading key (BYBIT_API_KEY) keeps
      withdrawals disabled.

Not verified from this sandbox (Bybit and Base are unreachable here); check each on the first small run:
  - Bybit credits a USDC transfer sent by a contract (`sendToVenue`) to the deposit address, and its deposit record
    carries the tx hash;
  - `/v5/account/withdrawal` returns the unified account's transferable USDC/USDT, and a withdrawal from the FUND
    wallet on chain BASE lands at the vault;
  - the conservative NAV matches the account within the close-cost margin (`vault-status` prints every part)."""
from __future__ import annotations
import json, logging, math, os, time, uuid
import httpx

from .live import BybitLive, LiveError, _f

log = logging.getLogger("shortbook.vault")
VAULT_CONFIRM = "I_ACCEPT_TOTAL_LOSS_RISK"
USDC = 10**6

SCHEMA = """
CREATE TABLE IF NOT EXISTS vault_moves (
  id INTEGER PRIMARY KEY, kind TEXT, ref TEXT UNIQUE, amount REAL, status TEXT, ts REAL, done_ts REAL, note TEXT);
"""

# function selectors (cast sig) of MZFStrategyVault
SEL = {
    "reportNav": "0ee27617", "sendToVenue": "8baf9be3", "settle": "8df82800", "accountedIdle": "1dc17c87",
    "offchainNav": "2e7d6463", "inTransitOut": "15b82396", "inTransitIn": "f424be6f", "navAsOf": "da175405",
    "totalAssets": "01e1d114", "queuedAssets": "13b18d9f", "freeIdle": "e84713eb", "queueHead": "96523644",
    "queueLength": "ab91c7b0", "maxNavAge": "d3d86052",
}


def enc(*args) -> str:
    """ABI-encode uints and addresses (static types only)."""
    out = ""
    for a in args:
        if isinstance(a, str):
            out += a.lower().removeprefix("0x").rjust(64, "0")
        else:
            if a < 0:
                raise ValueError("negative uint")
            out += f"{int(a):064x}"
    return out


def to_units(usd: float) -> int:
    return max(0, int(math.floor(usd * USDC)))


# ---------------------------------------------------------------- conservative mark
def close_cost(size: float, mark: float, ask: float, turnover24: float, fee: float, impact_k: float) -> float:
    """USD it would cost now to buy back `size` of a short marked at `mark`: the ask above the mark, the taker fee and
    the backtest's impact (k * sqrt(notional / 24 h turnover), capped at 5%)."""
    notional = size * mark
    if notional <= 0:
        return 0.0
    impact = min(0.05, impact_k * math.sqrt(notional / turnover24)) if turnover24 > 0 else 0.05
    return size * max(0.0, ask - mark) + notional * (fee + impact)


def conservative_nav(equity: float, fund: float, shorts: list[dict], fee: float, impact_k: float) -> tuple[float, float]:
    """(nav, total close cost). Unified equity already holds unrealised P&L at mark and funding to date."""
    cost = sum(close_cost(p["size"], p["mark"], p["ask"], p["turnover24"], fee, impact_k) for p in shorts)
    return equity + fund - cost, cost


# ---------------------------------------------------------------- chain (Base JSON-RPC)
class Chain:
    def __init__(self, rpc: str, vault: str, chain_id: int, client=None, signer=None, now=time.time, sleep=time.sleep):
        self.rpc, self.vault, self.chain_id = rpc, vault, chain_id
        self.c = client or httpx.Client(timeout=15)
        self.signer = signer or sign_eip1559
        self.now, self.sleep = now, sleep
        self._id = 0

    def _rpc(self, method: str, params: list):
        self._id += 1
        r = self.c.post(self.rpc, json={"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        d = r.json()
        if d.get("error"):
            raise LiveError(f"rpc {method}: {d['error'].get('message') if isinstance(d['error'], dict) else d['error']}")
        return d.get("result")

    def call(self, name: str, *args, frm: str | None = None) -> int:
        tx = {"to": self.vault, "data": "0x" + SEL[name] + enc(*args)}
        if frm:
            tx["from"] = frm
        out = self._rpc("eth_call", [tx, "latest"])
        return int(out, 16) if out and out != "0x" else 0

    def can(self, name: str, *args, frm: str) -> bool:
        """Would this call succeed now (eth_call does not revert)?"""
        try:
            self.call(name, *args, frm=frm)
            return True
        except LiveError:
            return False

    def block_ts(self) -> int:
        return int(self._rpc("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)

    def state(self) -> dict:
        st = {k: self.call(k) for k in ("accountedIdle", "offchainNav", "inTransitOut", "inTransitIn", "navAsOf",
                                        "totalAssets", "queuedAssets", "freeIdle", "queueHead", "queueLength",
                                        "maxNavAge")}
        st["usd"] = {k: st[k] / USDC for k in ("accountedIdle", "offchainNav", "inTransitOut", "inTransitIn",
                                               "totalAssets", "queuedAssets", "freeIdle")}
        return st

    def send(self, key: str, name: str, *args, wait_s: float = 90.0) -> str:
        """Sign and send one call to the vault; wait for the receipt; raise if it reverted."""
        frm = address_of(key)
        data = "0x" + SEL[name] + enc(*args)
        nonce = int(self._rpc("eth_getTransactionCount", [frm, "pending"]), 16)
        base = int(self._rpc("eth_getBlockByNumber", ["latest", False])["baseFeePerGas"], 16)
        tip = int(self._rpc("eth_maxPriorityFeePerGas", []), 16)
        gas = int(self._rpc("eth_estimateGas", [{"from": frm, "to": self.vault, "data": data}]), 16)
        tx = {"chainId": self.chain_id, "nonce": nonce, "to": self.vault, "value": 0, "data": data,
              "gas": int(gas * 1.3) + 10_000, "maxPriorityFeePerGas": tip, "maxFeePerGas": 2 * base + tip}
        try:   # eth-account wants checksummed addresses; config may hold lower case
            from eth_utils import to_checksum_address
            tx["to"] = to_checksum_address(self.vault)
        except ImportError:
            pass
        h = self._rpc("eth_sendRawTransaction", [self.signer(key, tx)])
        t0 = self.now()
        while self.now() - t0 < wait_s:
            rc = self._rpc("eth_getTransactionReceipt", [h])
            if rc:
                if int(rc.get("status", "0x0"), 16) != 1:
                    raise LiveError(f"{name} reverted: {h}")
                return h
            self.sleep(2)
        raise LiveError(f"{name}: no receipt after {wait_s:.0f}s ({h})")


def address_of(key: str) -> str:
    from eth_account import Account   # optional dependency: pip install eth-account (vault mode only)
    return Account.from_key(key).address


def sign_eip1559(key: str, tx: dict) -> str:
    from eth_account import Account
    signed = Account.sign_transaction({**tx, "type": 2}, key)
    raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
    return "0x" + raw.hex().removeprefix("0x")


# ---------------------------------------------------------------- Bybit account reads and cash moves
class BybitVault(BybitLive):
    """Reads for the NAV, plus the transfer and withdrawal calls. Instantiate the withdrawal client with the
    withdrawal-only key; reads work with either key."""

    def fund_balances(self) -> dict:
        d = self._req("GET", "/v5/asset/transfer/query-account-coins-balance", {"accountType": "FUND", "coin": "USDC,USDT"})
        return {b.get("coin"): _f(b.get("walletBalance")) for b in d.get("balance") or []}

    def shorts(self) -> list[dict]:
        d = self._req("GET", "/v5/position/list", {"category": "linear", "settleCoin": "USDT", "limit": 200})
        out = []
        for p in d.get("list") or []:
            if p.get("side") != "Sell" or _f(p.get("size")) <= 0:
                continue
            t = self._req("GET", "/v5/market/tickers", {"category": "linear", "symbol": p["symbol"]})
            t = (t.get("list") or [{}])[0]
            out.append({"symbol": p["symbol"], "size": _f(p.get("size")), "mark": _f(p.get("markPrice")),
                        "ask": _f(t.get("ask1Price")) or _f(p.get("markPrice")), "turnover24": _f(t.get("turnover24h"))})
        return out

    def transferable(self, coin: str) -> float:
        d = self._req("GET", "/v5/account/withdrawal", {"coinName": coin})
        return _f(d.get("availableWithdrawal"))

    def deposits(self, coin: str = "USDC") -> list[dict]:
        d = self._req("GET", "/v5/asset/deposit/query-record", {"coin": coin, "limit": 50})
        return d.get("rows") or []

    def transfer(self, frm: str, to: str, coin: str, amount: float) -> None:
        self._req("POST", "/v5/asset/transfer/inter-transfer",
                  {"transferId": str(uuid.uuid4()), "coin": coin, "amount": f"{amount:.2f}",
                   "fromAccountType": frm, "toAccountType": to})

    def to_fund(self, coin: str, amount: float) -> None:
        self.transfer("UNIFIED", "FUND", coin, amount)

    def buy_usdc(self, usdt: float) -> None:
        """Turn USDT (short P&L settles in USDT) into USDC on the spot book before a withdrawal."""
        self._req("POST", "/v5/order/create", {"category": "spot", "symbol": "USDCUSDT", "side": "Buy",
                                               "orderType": "Market", "qty": f"{usdt:.2f}", "marketUnit": "quoteCoin"})

    def withdraw(self, amount: float, address: str, chain: str) -> str:
        d = self._req("POST", "/v5/asset/withdraw/create",
                      {"coin": "USDC", "chain": chain, "address": address, "amount": f"{amount:.6f}",
                       "timestamp": int(self.now() * 1000), "forceChain": 1, "accountType": "FUND", "feeType": 0})
        return str(d.get("id") or "")


# ---------------------------------------------------------------- the pass
class VaultSync:
    def __init__(self, cfg, store, env=os.environ, chain: Chain | None = None, bybit=None, bybit_wd=None,
                 now=time.time):
        self.cfg, self.s, self.now = cfg, store, now
        self.real = env.get("SB_VAULT_CONFIRM") == VAULT_CONFIRM
        self.reporter_key = env.get("VAULT_REPORTER_KEY")
        self.operator_key = env.get("VAULT_OPERATOR_KEY")
        self.chain = chain or (Chain(cfg.vault_rpc, cfg.vault_address, cfg.vault_chain_id) if cfg.vault_address else None)
        self.bybit = bybit or (BybitVault(env["BYBIT_API_KEY"], env["BYBIT_API_SECRET"])
                               if env.get("BYBIT_API_KEY") and env.get("BYBIT_API_SECRET") else None)
        self.bybit_wd = bybit_wd or (BybitVault(env["BYBIT_WD_API_KEY"], env["BYBIT_WD_API_SECRET"])
                                     if env.get("BYBIT_WD_API_KEY") and env.get("BYBIT_WD_API_SECRET") else None)
        with self.s.lock:
            self.s.db.executescript(SCHEMA)

    @property
    def mode(self) -> str:
        return "real" if self.real else "dry"

    def moves(self, where="1=1", args=()):
        return self.s.q(f"SELECT * FROM vault_moves WHERE {where} ORDER BY id", args)

    # parts -------------------------------------------------------------
    def mark(self) -> dict:
        eq = self.bybit.equity()
        bal = self.bybit.fund_balances()
        fund = sum(bal.values())
        shorts = self.bybit.shorts()
        nav, cost = conservative_nav(eq, fund, shorts, self.cfg.vault_close_fee_pct / 100, self.cfg.impact_k)
        return {"ts": self.now(), "equity": eq, "fund": fund, "fund_usdc": bal.get("USDC", 0.0), "close_cost": cost,
                "nav": nav, "shorts": len(shorts)}

    def sweep(self, fund_usdc: float) -> float:
        """Move USDC that landed in the funding wallet (vault sends) into the trading account. NAV-neutral: both
        wallets are in the mark. Runs after the report, so this pass's mark never sees it twice."""
        if fund_usdc < self.cfg.vault_min_move_usd or not self.bybit_wd:
            return 0.0
        amt = math.floor(fund_usdc * 100) / 100
        try:
            self.bybit_wd.transfer("FUND", "UNIFIED", "USDC", amt)
        except Exception as e:
            self.s.event("vault_error", step="sweep", error=str(e)[:300])
            return 0.0
        return amt

    def landed(self) -> tuple[float, list[int]]:
        """Venue sends that Bybit has credited. Read after `mark()`: a credit in between only makes the NAV low."""
        pend = self.moves("kind='out' AND status='sent'")
        if not pend:
            return 0.0, []
        done = {str(r.get("txID", "")).lower() for r in self.bybit.deposits() if int(_f(r.get("status"))) == 3}
        ids, tot = [], 0.0
        for m in pend:
            if m["ref"].lower() in done:
                ids.append(m["id"])
                tot += m["amount"]
        return tot, ids

    def shortfall(self, st: dict) -> float:
        u = st["usd"]
        return u["queuedAssets"] - u["accountedIdle"] - u["inTransitIn"]

    def pull(self, need: float) -> float:
        """Withdraw up to `need` (+$1 for rounding) of free USDC from Bybit to the vault. Returns the amount sent."""
        wd = self.bybit_wd
        if not wd:
            raise LiveError("no Bybit withdrawal key (BYBIT_WD_API_KEY/SECRET)")
        want = need + 1.0
        usdc = wd.transferable("USDC")
        if usdc < want:
            usdt = wd.transferable("USDT")
            conv = min(usdt, (want - usdc) * 1.002)
            if conv >= 1:
                wd.buy_usdc(conv)
                usdc = wd.transferable("USDC")
        amt = math.floor(min(want, usdc) * 100) / 100
        if amt < self.cfg.vault_min_move_usd:
            return 0.0
        wd.to_fund("USDC", amt)
        wid = wd.withdraw(amt, self.cfg.vault_address, self.cfg.vault_withdraw_chain)
        self.s.x("INSERT INTO vault_moves (kind, ref, amount, status, ts) VALUES ('in', ?, ?, 'booked', ?)",
                 (wid or f"wd{int(self.now())}", amt, self.now()))
        return amt

    # one pass ------------------------------------------------------------
    def sync(self) -> dict:
        if not (self.chain and self.bybit):
            out = {"mode": self.mode, "skipped": "vault_address or Bybit keys missing"}
            self.s.put("vault_last", out)
            return out
        st = self.chain.state()
        m = self.mark()
        landed, landed_ids = self.landed()
        need = self.shortfall(st)
        inbound = 0.0
        nav = m["nav"]
        notes = []
        if self.real and not self.reporter_key:
            raise LiveError("no VAULT_REPORTER_KEY")
        if need >= self.cfg.vault_min_move_usd:
            if self.real:
                try:
                    inbound = self.pull(need)
                except Exception as e:
                    self.s.event("vault_error", step="pull", error=str(e)[:300])
                    notes.append(f"pull failed: {e}")
            else:
                notes.append(f"would withdraw ${need + 1:,.2f} from Bybit")
            nav -= inbound + (self.cfg.vault_withdraw_fee_usd if inbound else 0)
        asof = min(int(m["ts"]), self.chain.block_ts())
        report = {"nav": round(nav, 6), "landed_out": landed, "new_inbound": inbound, "as_of": asof}
        sent = settled = swept = 0.0
        if self.real:
            tx = self.chain.send(self.reporter_key, "reportNav", to_units(nav), to_units(landed), to_units(inbound), asof)
            for i in landed_ids:
                self.s.x("UPDATE vault_moves SET status='landed', done_ts=? WHERE id=?", (self.now(), i))
            report["tx"] = tx
            st = self.chain.state()
            if st["queueHead"] < st["queueLength"] and self.chain.can("settle", 0, frm=address_of(self.reporter_key)):
                self.chain.send(self.reporter_key, "settle", 0)
                settled = 1
                st = self.chain.state()
            free = st["usd"]["freeIdle"]
            if free >= self.cfg.vault_min_move_usd and self.operator_key and self.cfg.vault_deposit_address:
                h = self.chain.send(self.operator_key, "sendToVenue", self.cfg.vault_deposit_address, st["freeIdle"])
                self.s.x("INSERT INTO vault_moves (kind, ref, amount, status, ts) VALUES ('out', ?, ?, 'sent', ?)",
                         (h, free, self.now()))
                sent = free
            swept = self.sweep(m["fund_usdc"])
            if st["inTransitIn"] == 0:   # every withdrawal to the vault has been booked there
                self.s.x("UPDATE vault_moves SET status='landed', done_ts=? WHERE kind='in' AND status='booked'",
                         (self.now(),))
        else:
            free = st["usd"]["freeIdle"]
            if free >= self.cfg.vault_min_move_usd:
                notes.append(f"would send ${free:,.2f} to Bybit")
        if self.real:
            sizing = st["usd"]["totalAssets"] - st["usd"]["queuedAssets"]
        else:   # what the vault would hold after this report
            u = st["usd"]
            sizing = nav + u["accountedIdle"] + (u["inTransitOut"] - landed) + u["inTransitIn"] + inbound - u["queuedAssets"]
        out = {"mode": self.mode, "ts": self.now(), "vault": st["usd"], "queue": [st["queueHead"], st["queueLength"]],
               "mark": m, "report": report, "settled": settled, "sent_to_venue": sent, "swept_to_trading": swept,
               "notes": notes, "sizing_nav": max(0.0, sizing)}
        self.s.put("vault_last", out)
        self.s.event("vault_report" if self.real else "vault_dry", **{k: out[k] for k in ("report", "notes")})
        log.info("VAULT %s NAV $%.2f (close cost $%.2f), landed $%.2f, inbound $%.2f, sent $%.2f %s",
                 self.mode.upper(), nav, m["close_cost"], landed, inbound, sent, "; ".join(notes))
        return out

    def status(self) -> dict:
        return {"mode": self.mode, "vault": self.cfg.vault_address, "chain_id": self.cfg.vault_chain_id,
                "deposit_address": self.cfg.vault_deposit_address, "last": self.s.get("vault_last"),
                "moves": [dict(r) for r in self.moves()][-30:]}


def sizing_nav(store, max_age_s: float, now: float | None = None) -> float | None:
    """Vault NAV net of queued exits from the last pass, or None when it is older than `max_age_s`."""
    last = store.get("vault_last") or {}
    if not last.get("ts") or "sizing_nav" not in last:
        return None
    if (time.time() if now is None else now) - last["ts"] > max_age_s:
        return None
    return float(last["sizing_nav"])


def dumps(x) -> str:
    return json.dumps(x, indent=2, default=str)
