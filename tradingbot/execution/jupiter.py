"""Live executor: USDC <-> token swaps through Jupiter, signed locally, sent via Solana RPC.

Real money. Only built for live mode or a canary book, and only with the confirmation phrase.
The wallet should hold only USDC you can afford to lose entirely, plus a little SOL for fees.

Every fill is read from the confirmed transaction itself (the wallet's pre/post token balances and the
fee payer's SOL change), so trades running at the same time can't mix their balance changes, and the
journal records what happened on-chain. Built for the launch canary (11-05):
  - balances and transactions are read at 'confirmed' (RPC defaults to 'finalized', ~13 s behind),
  - confirmation is polled every CONFIRM_POLL_S, and a transaction not seen by CONFIRM_TIMEOUT_S is
    looked up once more before it counts as dropped (a blockhash lives ~60-90 s),
  - buys are refused before sending when the wallet's USDC or SOL is short,
  - Jupiter's impact figure is replaced by our own probe on seconds-old tokens (as the simulator),
  - sells use a wider slippage (an exit must go through), and an emptied token account is closed
    afterwards so its rent (~0.0015 SOL) comes back; the reclaimed SOL counts in the sale's proceeds.
    A dropped close is built again (CLOSE_TRIES), and `sweep` closes every empty account left behind
    (11-06 on-chain: 3 of 6 one-cent trades' closes never landed, and routes leave wSOL / fee-token
    accounts open). Not recoverable: on a fresh pumpswap pool the first buyers also pay the rent of the
    coin creator's fee account (~0.0015 SOL), so a buy costs ~0.003 SOL of SOL however small it is.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time

import httpx

from tradingbot.config import Config
from tradingbot.data.jupiter import HELIUS_RPC, RATE_LIMITED, USDC_DECIMALS, USDC_MINT, Jupiter
from tradingbot.execution.base import Fill, failed
from tradingbot.execution.sim import own_impact

log = logging.getLogger(__name__)

CONFIRM_TIMEOUT_S = 75
CONFIRM_POLL_S = 0.4
RESEND_S = 2.0  # send the same signed transaction again this often until it lands or its blockhash expires
TX_FETCH_TRIES = 8  # getTransaction can lag the status by a moment
TX_FETCH_WAIT_S = 0.5
TX_VERSION = 1
MIN_SOL = 0.01  # keep this much SOL for fees and token-account rent, or refuse to buy
BURN = bytes([8])  # SPL Token / Token-2022 Burn instruction (followed by the u64 amount)
CLOSE_ACCOUNT = bytes([9])  # SPL Token / Token-2022 CloseAccount instruction
TOKEN_PROGRAMS = ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
CLOSE_TRIES = 3  # a close whose transaction was dropped is built again with a fresh blockhash
CLOSE_BATCH = 8  # empty accounts closed per transaction by the sweep
DUST_SHARE = 1e-6  # a sale leaving at most this share of the balance sells the rest too
NOT_SENT = "not sent:"  # note prefix: nothing went out (preflight refused, build failed); retry soon
DEFAULT_PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
def rpc_url(cfg: Config) -> str:
    """The configured RPC; else Helius on the main key, the paid live account (11-10, user: the main key is only
    for live trading and the scorer; the backup is the research account and real money never uses it)."""
    from tradingbot.data.helius import main_key
    if cfg.solana_rpc_url != DEFAULT_PUBLIC_RPC:
        return cfg.solana_rpc_url
    key = main_key()
    return f"{HELIUS_RPC}?api-key={key}" if key else cfg.solana_rpc_url


def _rpc_name(url: str) -> str:
    """The RPC named for logs without the key in its query string."""
    if "helius" not in url:
        return url
    from tradingbot.data import helius as hl
    return "helius (main key)" if hl.main_key() and hl.main_key() in url else "helius (other key)"


def load_keypair(text: str):
    """A Solana key in either common form: the JSON array of 64 numbers (solana-keygen's file) or the base58
    string a wallet app exports (Phantom, Solflare). Surrounding whitespace and quotes are ignored."""
    from solders.keypair import Keypair  # optional dependency: pip install .[live]

    text = text.strip().strip('"').strip("'").strip()
    if text.startswith("["):
        return Keypair.from_bytes(bytes(json.loads(text)))
    return Keypair.from_base58_string(text)


def _amount(acct: dict) -> int:
    return int(acct["account"]["data"]["parsed"]["info"]["tokenAmount"]["amount"])


def _mint(acct: dict) -> str:
    return acct["account"]["data"]["parsed"]["info"].get("mint", "")


SECRET_KEYPAIR_PATH ="/run/secrets/keypair.json"  # written by deploy/entrypoint.sh, never on the volume


def read_keypair(cfg: Config):
    """The wallet key: the configured file, else the entrypoint's in-memory copy, else the TB_KEYPAIR_JSON secret
    itself. A `fly machine exec` command doesn't pass through the entrypoint, so it has neither TB_KEYPAIR_PATH
    nor (if the machine wasn't restarted after the secret was set) the file, but it does see the secret."""
    for path in (cfg.keypair_path, SECRET_KEYPAIR_PATH):
        if path and os.path.exists(path):
            with open(path) as fh:
                return load_keypair(fh.read())
    if os.environ.get("TB_KEYPAIR_JSON"):
        return load_keypair(os.environ["TB_KEYPAIR_JSON"])
    raise FileNotFoundError(f"no wallet key: {cfg.keypair_path} and {SECRET_KEYPAIR_PATH} are missing and the "
                            "TB_KEYPAIR_JSON secret is not set (fly secrets import -a supermeme)")


class JupiterExecutor:
    def __init__(self, cfg: Config, jupiter: Jupiter, http: httpx.Client | None = None, keypair=None,
                 priority_fee_sol: float | None = None, sell_slippage_bps: int | None = None,
                 sleep=time.sleep):
        if keypair is None:
            keypair = read_keypair(cfg)
        self.keypair = keypair
        self.owner = str(keypair.pubkey())
        self.cfg = cfg
        self.jup = jupiter
        self.http = http or httpx.Client(timeout=20)
        self.priority_fee_sol = cfg.priority_fee_sol if priority_fee_sol is None else priority_fee_sol
        self.sell_slippage_bps = sell_slippage_bps
        self.sleep = sleep
        self._pending: dict[str, tuple] = {}  # signature -> (signed bytes, last valid block height) until settled
        self.last_note = ""

    @property
    def rpc_url(self) -> str:
        # Worked out on every call (11-10): it was fixed at start-up, so a fresh process kept the main Helius key
        # after it ran out of credits and read the funded wallet as $0 (Helius's refusal isn't JSON).
        return rpc_url(self.cfg)

    def _decimals(self, mint: str) -> int | None:
        """Jupiter's price-list decimals, else the mint's own over this executor's RPC (the live key), so a
        seconds-old token's buy never depends on the shared research keys."""
        dec = self.jup.decimals(mint)
        if dec is not None:
            return dec
        res = self._rpc("getTokenSupply", [mint])
        try:
            return int(res["value"]["decimals"])
        except (TypeError, KeyError, ValueError):
            return None

    # --- public -------------------------------------------------------------
    def buy(self, token: str, usd: float, ref_price: float) -> Fill | None:
        """None = declined before sending (reason in `last_note`); a Fill with ok=False = sent and failed."""
        decimals = self._decimals(token)
        if decimals is None:
            self.last_note = "token decimals unknown"
            return None
        usdc = self.token_balance(USDC_MINT) / 10**USDC_DECIMALS
        if usdc < usd:
            self.last_note = f"wallet has ${usdc:.2f} USDC"
            return None
        sol = self.sol_balance()
        if sol is None or sol < MIN_SOL:
            self.last_note = f"wallet SOL low ({sol if sol is not None else '?'})"
            return None
        in_raw = int(usd * 10**USDC_DECIMALS)
        q = self.jup.quote(USDC_MINT, token, in_raw)
        if q is None:
            self.last_note = self._why_none("no route")
            return None
        impact = q.price_impact_pct
        if impact > self.cfg.max_price_impact_pct:
            def estimate(qq):
                if not ref_price or ref_price <= 0 or not qq.out_raw:
                    return None
                return max(0.0, (usd / (qq.out_raw / 10**decimals) / ref_price - 1) * 100)
            impact = own_impact(self.jup, USDC_MINT, token, in_raw, q, estimate)
        if impact > self.cfg.max_price_impact_pct:
            self.last_note = f"price impact {impact:.2f}%"
            return None
        sent = self._send_swap(q)
        if sent.startswith(NOT_SENT):
            self.last_note = sent
            return None
        res = self._settle(sent, token)
        if not res["ok"]:
            self.last_note = res["note"]
            return failed(res["fee_usd"], res["note"])
        got, spent = res["token"], -res["usdc"]
        if got <= 0 or spent <= 0:
            self.last_note = "confirmed but no tokens received"
            return failed(res["fee_usd"], self.last_note)
        qty = got / 10**decimals
        swap_usd = spent / 10**USDC_DECIMALS
        self.last_note = "ok"
        return Fill(qty=qty, price=swap_usd / qty, usd=swap_usd + res["fee_usd"], fee_usd=res["fee_usd"],
                    tx=sent, note="ok")

    def sell(self, token: str, qty: float, ref_price: float) -> Fill | None:
        decimals = self._decimals(token)
        if decimals is None:
            return failed(0.0, "token decimals unknown")
        held = self.token_balance(token)
        raw_in = min(round(qty * 10**decimals), held)
        if held - raw_in <= max(1, held * DUST_SHARE):  # sell the float-rounding dust too, or the account can't be closed
            raw_in = held
        if raw_in <= 0:
            log.warning("no %s balance to sell", token)
            return failed(0.0, "no balance")
        q = self.jup.quote(token, USDC_MINT, raw_in, self.sell_slippage_bps)
        if q is None:
            return failed(0.0, self._why_none("no route"))
        sent = self._send_swap(q)
        if sent.startswith(NOT_SENT):
            return failed(0.0, sent)  # nothing landed: the engine retries
        res = self._settle(sent, token)
        if not res["ok"]:
            return failed(res["fee_usd"], res["note"])
        sold_raw, proceeds_raw = -res["token"], res["usdc"]
        if sold_raw <= 0:
            return failed(res["fee_usd"], "confirmed but no tokens sold")
        sold = sold_raw / 10**decimals
        proceeds = proceeds_raw / 10**USDC_DECIMALS
        fee = res["fee_usd"]
        if raw_in >= held:  # sold everything: close the empty account and take its rent back
            fee -= self.close_empty(token)
        return Fill(qty=sold, price=proceeds / sold, usd=proceeds - fee, fee_usd=fee, tx=sent, note="ok")

    # --- wallet ---------------------------------------------------------------
    def token_accounts(self, mint: str) -> list[dict]:
        res = self._rpc("getTokenAccountsByOwner", [self.owner, {"mint": mint},
                                                    {"encoding": "jsonParsed", "commitment": "confirmed"}]) or {}
        return res.get("value") or []

    def token_balance(self, mint: str) -> int:
        return sum(_amount(a) for a in self.token_accounts(mint))

    def sol_balance(self) -> float | None:
        res = self._rpc("getBalance", [self.owner, {"commitment": "confirmed"}])
        return None if res is None else res.get("value", 0) / 1e9

    def close_empty(self, mint: str) -> float:
        """Close this wallet's empty token accounts for `mint`; returns the USD value of the SOL that came back
        (rent minus the fee), 0 if nothing was closed. Best effort: a failure only leaves the rent locked (the
        sweep, CLI `canary-sweep`, gets it back later)."""
        try:
            accounts = [a for a in self.token_accounts(mint) if _amount(a) == 0]
            return self._close(accounts)[1] if accounts else 0.0
        except Exception:  # noqa: BLE001 (closing an account must never break a sale)
            log.warning("closing the empty %s account failed", mint, exc_info=True)
            return 0.0

    def burn_close(self, mint: str) -> float:
        """Burn this wallet's whole balance of `mint` and close the account in one transaction, to get the rent back
        from a token that can no longer be sold (a pulled pool). Returns the USD of SOL back net of the fee, 0 if
        nothing was done. Only for worthless leftovers: the tokens are destroyed. Best effort, never raises."""
        try:
            from solders.hash import Hash
            from solders.instruction import AccountMeta, Instruction
            from solders.message import MessageV0
            from solders.pubkey import Pubkey
            from solders.transaction import VersionedTransaction

            me = self.keypair.pubkey()
            ixs = []
            for a in self.token_accounts(mint):
                amt, program = _amount(a), Pubkey.from_string(a["account"]["owner"])
                acct = Pubkey.from_string(a["pubkey"])
                if amt > 0:
                    ixs.append(Instruction(program, BURN + int(amt).to_bytes(8, "little"),
                                           [AccountMeta(acct, False, True),
                                            AccountMeta(Pubkey.from_string(mint), False, True),
                                            AccountMeta(me, True, False)]))
                ixs.append(Instruction(program, CLOSE_ACCOUNT, [AccountMeta(acct, False, True),
                                                                AccountMeta(me, False, True),
                                                                AccountMeta(me, True, False)]))
            if not ixs:
                return 0.0
            latest = (self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}]) or {}).get("value") or {}
            if not latest.get("blockhash"):
                return 0.0
            tx = VersionedTransaction(MessageV0.try_compile(me, ixs, [], Hash.from_string(latest["blockhash"])),
                                      [self.keypair])
            raw = base64.b64encode(bytes(tx)).decode()
            sig = self._rpc("sendTransaction", [raw, {"encoding": "base64", "skipPreflight": False, "maxRetries": 0}])
            if not sig:
                return 0.0
            self._pending[sig] = (raw, latest.get("lastValidBlockHeight"))
            res = self._settle(sig, None)
            return -res["fee_usd"] if res["ok"] else 0.0
        except Exception:  # noqa: BLE001 (a leftover burn must never break trading)
            log.warning("burn+close of %s failed", mint, exc_info=True)
            return 0.0

    def all_token_accounts(self) -> list[dict]:
        """Every token account this wallet owns, under both token programs."""
        out = []
        for program in TOKEN_PROGRAMS:
            res = self._rpc("getTokenAccountsByOwner", [self.owner, {"programId": program},
                                                        {"encoding": "jsonParsed", "commitment": "confirmed"}]) or {}
            out += res.get("value") or []
        return out

    def sweep(self, keep: set[str] = frozenset(), apply: bool = True) -> dict:
        """Close every empty token account except USDC's and those of mints in `keep` (open positions), to get
        their rent back. Jupiter routes and pumpswap leave empty accounts behind (wSOL, fee tokens, a sale whose
        close was dropped). Accounts still holding tokens are only listed: closing them would need a burn."""
        accounts = self.all_token_accounts()
        empty = [a for a in accounts if _amount(a) == 0 and _mint(a) != USDC_MINT and _mint(a) not in keep]
        held = [{"account": a["pubkey"], "mint": _mint(a), "amount": _amount(a)} for a in accounts
                if _amount(a) > 0 and _mint(a) != USDC_MINT]
        rent = sum(int(a["account"].get("lamports") or 0) for a in empty) / 1e9
        out = {"empty_accounts": len(empty), "rent_sol": round(rent, 6), "holding_tokens": held, "closed": 0,
               "usd_back": 0.0}
        if not apply:
            return out
        for i in range(0, len(empty), CLOSE_BATCH):
            batch = empty[i:i + CLOSE_BATCH]
            ok, usd = self._close(batch)
            if ok:
                out["closed"] += len(batch)
                out["usd_back"] += usd
        out["usd_back"] = round(out["usd_back"], 4)
        return out

    def _close(self, accounts: list[dict]) -> tuple[bool, float]:
        """Close these empty accounts in one transaction, built again up to CLOSE_TRIES times if it is dropped
        (resent every RESEND_S while its blockhash lives, as swaps). (landed, USD of SOL back net of the fee)."""
        from solders.hash import Hash
        from solders.instruction import AccountMeta, Instruction
        from solders.message import MessageV0
        from solders.pubkey import Pubkey
        from solders.transaction import VersionedTransaction

        me = self.keypair.pubkey()
        ixs = [Instruction(Pubkey.from_string(a["account"]["owner"]), CLOSE_ACCOUNT,
                           [AccountMeta(Pubkey.from_string(a["pubkey"]), False, True),
                            AccountMeta(me, False, True), AccountMeta(me, True, False)]) for a in accounts]
        for _ in range(CLOSE_TRIES):
            latest = (self._rpc("getLatestBlockhash", [{"commitment": "confirmed"}]) or {}).get("value") or {}
            if not latest.get("blockhash"):
                continue
            tx = VersionedTransaction(MessageV0.try_compile(me, ixs, [], Hash.from_string(latest["blockhash"])),
                                      [self.keypair])
            raw = base64.b64encode(bytes(tx)).decode()
            sig = self._rpc("sendTransaction", [raw, {"encoding": "base64", "skipPreflight": False, "maxRetries": 0}])
            if not sig:  # preflight refused (e.g. already closed by an earlier try that landed late)
                return False, 0.0
            self._pending[sig] = (raw, latest.get("lastValidBlockHeight"))
            res = self._settle(sig, None)
            if res["ok"]:
                return True, -res["fee_usd"]  # negative cost = SOL came back
            if not res["note"].startswith("not confirmed"):  # reverted: trying again won't help
                return False, 0.0
            log.warning("account close %s dropped; building it again", sig)
        return False, 0.0

    # --- internals ------------------------------------------------------------
    def _why_none(self, default: str) -> str:
        why = getattr(self.jup, "last_failure", lambda: default)()
        return why if why == RATE_LIMITED else default

    def _send_swap(self, q) -> str:
        """Build, sign and send the swap. Returns the signature, or a note (str prefixed 'not sent:') when
        nothing went out. Signatures are base58 and never contain a space, so the two can't be confused."""
        from solders.transaction import VersionedTransaction

        try:
            swap = self.jup.http.post("/swap/v1/swap", json={
                "quoteResponse": q.raw,
                "userPublicKey": self.owner,
                "dynamicComputeUnitLimit": True,
                "prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {
                    "priorityLevel": "veryHigh",
                    "maxLamports": int(self.priority_fee_sol * 1e9),
                }},
            })
        except httpx.HTTPError as exc:
            log.error("swap build failed: %s", exc)
            return "not sent: swap build failed"
        if swap.status_code != 200:
            log.error("swap build failed: %s", swap.text[:300])
            return f"not sent: swap build HTTP {swap.status_code}"
        body = swap.json()
        unsigned = VersionedTransaction.from_bytes(base64.b64decode(body["swapTransaction"]))
        signed = VersionedTransaction(unsigned.message, [self.keypair])
        raw = base64.b64encode(bytes(signed)).decode()
        sig, err = self._rpc_err("sendTransaction", [raw, {"encoding": "base64", "skipPreflight": False, "maxRetries": 0}])
        if not sig:  # preflight simulation refused it (e.g. slippage): nothing landed, nothing paid
            return f"not sent: {str(err)[:120] if err else 'send failed'}"
        # An unstaked send is often dropped when Solana is busy (11-06: 3 of 4 smoke buys never landed), so _await
        # sends the same signed bytes again every RESEND_S until it lands or its blockhash expires. The same
        # signature can only land once, so resending never buys twice.
        self._pending[sig] = (raw, body.get("lastValidBlockHeight"))
        log.info("swap sent %s", sig)
        return sig

    def _settle(self, sig: str, mint: str | None) -> dict:
        """Wait for the transaction and read what it did. {ok, note, token, usdc (raw deltas for this wallet),
        fee_usd (SOL the fee payer lost: fee + any new account rent, at the SOL price)}."""
        status = self._await(sig)
        tx = self._fetch_tx(sig) if status != "dropped" else None
        if tx is None:
            note = f"not confirmed (dropped) {sig}" if status == "dropped" else "confirmed but transaction not readable"
            if status != "dropped":
                log.error("tx %s confirmed but unreadable: balances may be off", sig)
            return {"ok": False, "note": note, "token": 0, "usdc": 0,
                    "fee_usd": 0.0 if status == "dropped" else self._sol_usd(self.priority_fee_sol)}
        meta = tx.get("meta") or {}
        pre, post = meta.get("preBalances") or [0], meta.get("postBalances") or [0]
        fee_usd = self._sol_usd((pre[0] - post[0]) / 1e9)
        if meta.get("err"):
            return {"ok": False, "note": f"reverted: {meta['err']}", "token": 0, "usdc": 0, "fee_usd": fee_usd}
        return {"ok": True, "note": "ok", "fee_usd": fee_usd,
                "token": self._delta(meta, mint) if mint else 0, "usdc": self._delta(meta, USDC_MINT)}

    def _await(self, sig: str) -> str:
        """'landed' (seen with confirmed status or an error), or 'dropped' after the timeout and one last look."""
        raw, last_valid = self._pending.pop(sig, (None, None))
        deadline = time.time() + CONFIRM_TIMEOUT_S
        next_send = time.time() + RESEND_S
        sends = 1
        while True:
            res = self._rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": time.time() >= deadline}]) or {}
            status = (res.get("value") or [None])[0]
            if status and (status.get("err") or status.get("confirmationStatus") in ("confirmed", "finalized")):
                return "landed"
            if time.time() >= deadline:
                log.warning("swap %s not seen after %d sends", sig, sends)
                return "dropped"
            if raw and time.time() >= next_send:
                height = self._rpc("getBlockHeight", [{"commitment": "confirmed"}])
                if last_valid and isinstance(height, int) and height > last_valid:
                    deadline = time.time()  # blockhash expired: it can never land; one last history look
                else:
                    self._rpc("sendTransaction", [raw, {"encoding": "base64", "skipPreflight": True, "maxRetries": 0}])
                    sends += 1
                next_send = time.time() + RESEND_S
            self.sleep(CONFIRM_POLL_S)

    def _fetch_tx(self, sig: str) -> dict | None:
        for _ in range(TX_FETCH_TRIES):
            tx = self._rpc("getTransaction", [sig, {"encoding": "jsonParsed", "commitment": "confirmed",
                                                    "maxSupportedTransactionVersion": TX_VERSION}])
            if tx:
                return tx
            self.sleep(TX_FETCH_WAIT_S)
        return None

    def _delta(self, meta: dict, mint: str) -> int:
        """This wallet's raw balance change of `mint` in one transaction."""
        def total(rows):
            return sum(int((r.get("uiTokenAmount") or {}).get("amount") or 0) for r in rows or []
                       if r.get("mint") == mint and r.get("owner") == self.owner)
        return total(meta.get("postTokenBalances")) - total(meta.get("preTokenBalances"))

    def _sol_usd(self, sol: float) -> float:
        price = self.jup.sol_price() or 0.0
        return sol * price

    def _rpc(self, method: str, params: list):
        return self._rpc_err(method, params)[0]

    def _rpc_err(self, method: str, params: list):
        """One JSON-RPC call; a refused or unreadable answer from Helius (the live key) is retried once on the
        public RPC."""
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        url, err = self.rpc_url, None
        for _ in range(3):
            body, err, resp = self._post(url, payload)
            if body is not None:
                if "error" in body:
                    log.error("rpc %s error: %s", method, body["error"])
                    return None, (body["error"] or {}).get("message", body["error"])
                return body.get("result"), None
            log.error("rpc %s failed on %s: %s", method, _rpc_name(url), err)
            nxt = self._fallback(url, resp, method)
            if not nxt or nxt == url:
                break
            url = nxt
        return None, err

    def _post(self, url: str, payload: dict):
        """(body, None, resp) for a readable 200 answer, else (None, reason, resp or None)."""
        try:
            resp = self.http.post(url, json=payload)
        except httpx.HTTPError as exc:
            return None, str(exc), None
        status = getattr(resp, "status_code", 200)
        try:
            body = resp.json()
        except ValueError:
            return None, f"HTTP {status}: {str(getattr(resp, 'text', ''))[:200]!r}", resp
        if status != 200 or not isinstance(body, dict):
            return None, f"HTTP {status}: {str(body)[:200]}", resp
        return body, None, resp

    def _fallback(self, url: str, resp, method: str) -> str | None:
        """Where to retry a failed call: the public RPC, once. Live execution never moves to (or moves) the shared
        research key: the backup belongs to the paper books and studies."""
        return DEFAULT_PUBLIC_RPC if "helius" in url else None
