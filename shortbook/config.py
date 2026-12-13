"""Settings. Every field can be overridden with an SB_<FIELD> environment variable."""
from __future__ import annotations
import dataclasses, os


@dataclasses.dataclass
class Config:
    db_path: str = "shortbook.db"
    book: str = ""                         # "" = the main (live-mirrored) book; "r3" etc. = an extra paper book
    cash_usd: float = 1_000_000.0          # paper fund size
    trade_pct: float = 10.0                # each short = up to this % of NAV
    oi_cap_pct: float = 2.0                # ... and at most this % of the venue's open interest
    gross_cap_pct: float = 100.0           # total open shorts <= this % of NAV
    hold_h: float = 168.0                  # cover after 7 days
    fee_round_trip_pct: float = 0.2        # taker fees + spread, round trip
    impact_k: float = 0.10                 # impact per side = k * sqrt(size / 24h perp volume)
    groups: str = "B:upbit,B:binance,B:coinbase,A:upbit"  # which listing groups are traded
    perp_venues: str = "binance,bybit,gate"   # read for age evidence and quotes
    trade_venues: str = ""                 # venues a short may be placed on ("" = every perp venue)
    exclude_bstocks: int = 1               # skip Binance bStocks tokenized stocks/ETFs ('B'-suffix tickers, no perp)
    stop_pct: float = 0.0                  # cover when the price is this % above entry (0 = off, as backtested)
    stop_profiles: str = ""                # extra leverage-profile variants with a stop, e.g. "25" (view only)
    listing_venues: str = "upbit,coinbase,binance"
    b_min_age_days: float = 7.0            # B: token traded elsewhere at least this long
    a_max_age_days: float = 3.0            # A: token's first listing at most this long ago
    max_price_ratio: float = 2.0           # listing price vs perp price must agree within this factor
    pending_max_h: float = 72.0            # stop waiting for a new market's first trade after this
    max_entry_delay_h: float = 2.0         # skip if we only see trading this long after it began
    detect_s: float = 30.0                 # listing poll interval
    venue_down_alert_s: float = 300.0      # log a venue_down event when a venue's market/contract read fails this long
    manage_s: float = 300.0                # price / funding / exit pass
    equity_s: float = 3600.0               # equity snapshot interval
    leverage_profiles: str = "1,2,3,4"     # live leverage profiles on the same shorts (shortbook/leverage.py)
    # live mirror (shortbook/live.py). live=1 runs DRY unless SB_LIVE_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK is set
    live: int = 0
    live_venues: str = "bybit,gate"        # first venue with the perp wins
    live_cash_usd: float = 1000.0          # dry-run NAV (real runs use exchange equity)
    live_trade_pct: float = 10.0           # each live short = this % of live NAV ...
    live_max_trade_usd: float = 150.0      # ... capped at this many dollars (0 = no dollar cap)
    live_gross_cap_pct: float = 100.0      # open live shorts <= this % of live NAV
    live_min_nav_usd: float = 750.0        # no new shorts below this NAV
    live_min_trade_usd: float = 10.0
    live_max_lag_s: float = 1800.0         # copy a paper short only within this long of its entry
    live_oi_cap_pct: float = 2.0           # vault mode: each live short <= this % of the venue's open interest
    # Bybit Copy Trading Classic (12-13): the Bybit key is the Master Trader sub-account. Followers only copy symbols
    # whose instruments-info copyTrading is both/utaOnly. live_copy_check=1 reads that flag before each Bybit entry;
    # live_noncopy says what a non-copyable Bybit symbol does: "gate" = next venue in live_venues (skip if none),
    # "bybit" = trade it on Bybit anyway (followers miss it), "skip" = no live trade
    live_copy_check: int = 0
    live_noncopy: str = "gate"
    # vault mode (shortbook/vault.py): the live mirror trades for an MZF strategy vault on Base. vault=1 runs DRY
    # unless SB_VAULT_CONFIRM=I_ACCEPT_TOTAL_LOSS_RISK is set. Sizing NAV = vault NAV net of queued exits, Bybit only,
    # no live_max_trade_usd cap, no NAV-floor halt (a vault with no deposits simply opens nothing)
    vault: int = 0
    vault_address: str = ""                # MZFStrategyVault proxy on Base
    vault_rpc: str = "https://mainnet.base.org"
    vault_chain_id: int = 8453
    vault_deposit_address: str = ""        # Bybit USDC deposit address on Base (timelock-whitelisted venue)
    vault_report_s: float = 300.0          # NAV report interval (the vault refuses NAV older than 15 min)
    vault_min_move_usd: float = 25.0       # smallest vault->Bybit send or Bybit->vault withdrawal
    vault_withdraw_chain: str = "BASE"     # Bybit chain name for USDC withdrawals to the vault
    vault_withdraw_fee_usd: float = 1.0    # Bybit's USDC withdrawal fee, taken off the reported NAV
    vault_close_fee_pct: float = 0.055     # taker fee per side used in the conservative close cost
    health_port: int = 8080
    watchdog_s: float = 900.0              # /health fails if the loop is older than this

    @classmethod
    def from_env(cls, env=os.environ, book: str | None = None) -> "Config":
        """SB_<FIELD>; with book='r3', SB_R3_<FIELD> wins over SB_<FIELD> (a second paper book in the same app)."""
        env = book_env(env, book) if book else env
        cfg = cls()
        for f in dataclasses.fields(cls):
            v = env.get("SB_" + f.name.upper())
            if v is None or v == "":
                continue
            t = type(getattr(cfg, f.name))
            setattr(cfg, f.name, t(v))
        return cfg

    def group_set(self) -> set[tuple[str, str]]:
        out = set()
        for g in self.groups.split(","):
            if ":" in g:
                k, v = g.strip().split(":", 1)
                out.add((k.upper(), v.lower()))
        return out

    def names(self, field: str) -> list[str]:
        return [x.strip().lower() for x in getattr(self, field).split(",") if x.strip()]


# a second paper book never runs the live mirror and keeps its own database and health port
BOOK_FORCED = {"SB_LIVE": "0", "SB_VAULT": "0"}


def book_env(env, book: str) -> dict:
    """Environment for an extra paper book: SB_<BOOK>_X overrides SB_X; own db/port defaults; never live."""
    pre = f"SB_{book.upper()}_"
    out = {k: v for k, v in env.items()}
    out["SB_DB_PATH"] = f"/data/shortbook_{book.lower()}.db"
    out["SB_HEALTH_PORT"] = "8081"
    out["SB_BOOK"] = book.lower()
    for k, v in env.items():
        if k.startswith(pre):
            out["SB_" + k[len(pre):]] = v
    out.update(BOOK_FORCED)
    out.pop("SB_LIVE_CONFIRM", None)
    out.pop("SB_VAULT_CONFIRM", None)
    return out
