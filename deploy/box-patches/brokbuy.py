"""brokbuy.py (12-14, Jerome): automated BROK limit buys + scale-out sells from the box wallet. REAL MONEY when armed.

One token only: BROK, Solana mint 2eqFvLZTCUNxNPSKVdcpjFPuudvP44fHSQVJHyVgETCH (any other mint is refused).
Every POLL_S seconds it asks Jupiter (free lite-api) for a quote at each order's real size and turns the fill
price into a market cap (price x on-chain supply). The quote already includes price impact, so a buy level
fires only when the price we would actually pay is at or below it.

  buys     --buy 600000:100,340000:200     market cap : USD. Each level fires once.
  breakout --buy-above 2000000:150         buy when the market cap is >= 2M on 3 polls in a row AND 5-min volume
                                           is rising (DexScreener m5 x 12 >= h1; unknown = no buy)
  cap      --max-usd 300                   total USD for all buys (hard ceiling HARD_MAX_USD = 5000: thin exit)
  sells    --tp 2:0.5,3:0.25,5:0.25        multiple of the average entry market cap : share of the tokens bought
  sells mc --tp-mc 3m:0.25,8m:0.25          absolute market cap : share of the tokens bought
  stop     --stop 0.5                      sell everything if the sell price falls to 0.5x the average entry
  stop mc  --stop-mc 300k                   sell everything once a sell would fill at or below this market cap
                                           (no more buys after any stop)
  time     --time-stop-h 72                sell half if no take-profit hit within 72 h of the first buy (0 = off)
  now      --buy-now-sol 1                 one buy of 1 SOL at the current price (once; impact guard applies)
  insiders --insider-exit                  sell everything when a watched top holder sells >= 25% of its bag
                                           (without the flag it only logs an ALERT)

Guards: price impact per order <= MAX_IMPACT_PCT (5%) or the order waits; slippage SLIP_BPS (300); sells go out
in clips of <= CLIP_USD ($1,500); the wallet always keeps KEEP_SOL (0.02); each level gets 3 send attempts.
Sends: Jupiter swap tx, signed with the box wallet (probe.py's key), sent to Helius staked RPC only, re-sent
every 2 s until it lands or its blockhash expires (same signature, so it can only land once). No Jito.

Dry run unless BOTH --fire and CONFIRM=1: it quotes and prints what it would do, sends nothing.
State (levels done, tokens, entry) is checkpointed to STATE after every fill (.tmp + os.replace), so a restart
resumes without buying a level twice. Every quote decision and fill is a JSON row in LOG.

Usage (box):
  cd /root/ls && set -a; . ~/.shredenv; set +a
  PYTHONPATH=/root/ls nohup ~/sv/bin/python -u prev2/brokbuy.py --buy 600000:100,340000:200 --max-usd 300 \
      --tp 2:0.5,3:0.25,5:0.25 > prev2/brokbuy.log 2>&1 &
  add --fire and CONFIRM=1 in front to arm. Stop: pkill -f '[b]rokbuy.py'. Status: brokbuy.py --status
"""
import base64, json, os, sys, time, urllib.parse, urllib.request

MINT = "2eqFvLZTCUNxNPSKVdcpjFPuudvP44fHSQVJHyVgETCH"
SOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
JUP = os.environ.get("JUP_BASE", "https://lite-api.jup.ag")
HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.environ.get("BROK_STATE", os.path.join(HERE, "brokbuy-state.json"))
LOG = os.environ.get("BROK_LOG", os.path.join(HERE, "brokbuy.jsonl"))
POLL_S = float(os.environ.get("POLL_S", "10"))
SLIP_BPS = int(os.environ.get("SLIP_BPS", "300"))
MAX_IMPACT_PCT = float(os.environ.get("MAX_IMPACT_PCT", "5"))
CLIP_USD = float(os.environ.get("CLIP_USD", "1500"))
KEEP_SOL = float(os.environ.get("KEEP_SOL", "0.02"))
PRIORITY_MAX_LAMPORTS = int(os.environ.get("PRIORITY_MAX_LAMPORTS", "200000"))   # 0.0002 SOL cap
HARD_MAX_USD = 5000.0
MAX_ATTEMPTS = 3
INSIDER_DROP = 0.25
# Top non-pool BROK token accounts from RugCheck 12-14 (holders #2-#4: 5.25%, 3.39%, 2.37% of supply).
INSIDERS = ["9zxvN9MSWuREfZTPge4KvoXq8PcVBCegSg6mQZDDi9Xh", "HkKE2bHQJfm9kw2ee2kNUYpb4k1KrdSKiT1UTTsRYz9q",
            "65uTpDLXByPJ6FkQCgqr2UVKn5hvSqdufovcd99xHHXz"]


# ---------- pure logic (tested offline) ----------

def parse_pairs(text, conv=float):
    """'600000:100,340000:200' -> [(600000.0, 100.0), ...]; accepts 600k / 1.2m."""
    out = []
    for part in [p for p in (text or "").split(",") if p.strip()]:
        a, b = part.split(":")
        out.append((num(a), conv(b)))
    return out


def num(s):
    s = s.strip().lower()
    mult = 1e3 if s.endswith("k") else 1e6 if s.endswith("m") else 1
    return float(s.rstrip("km")) * mult


def new_state():
    return {"levels": {}, "tokens_bought": 0, "tokens_sold": 0, "usd_spent": 0.0, "usd_got": 0.0,
            "entry_mc": None, "first_buy_ts": None, "tps": {}, "time_stop_done": False, "exit_all": None,
            "insider_base": {}, "attempts": {}}


def st_usd(st):
    return st.get("usd_spent", 0.0)


def held(st):
    return st["tokens_bought"] - st["tokens_sold"]


def buy_orders(st, buys, max_usd, above=()):
    """Buy levels still open and affordable under the cap: [(key, mc, usd, kind)]. kind 'below' = limit buy
    (fires at or below mc, highest first); 'above' = breakout buy (fires at or above mc, see breakout_ok)."""
    out, room = [], max_usd - st["usd_spent"]
    rows = [("%d" % mc, mc, usd, "below") for mc, usd in sorted(buys, reverse=True)]
    rows += [("a%d" % mc, mc, usd, "above") for mc, usd in sorted(above)]
    for key, mc, usd, kind in rows:
        if key in st["levels"] or st["attempts"].get("b" + key, 0) >= MAX_ATTEMPTS:
            continue
        usd = min(usd, room)
        if usd < 5:
            continue
        out.append((key, mc, usd, kind))
        room -= usd
    return out


BREAKOUT_TICKS = int(os.environ.get("BREAKOUT_TICKS", "3"))     # consecutive quotes at/above the level


def breakout_ok(st, key, level, quote_mc, impact_pct, vol_up):
    """Breakout buy: quote mc >= level on BREAKOUT_TICKS ticks in a row AND 5-min volume rising
    (vol_up True; None = unknown = no buy), impact guard as for limit buys. Updates the tick counter."""
    seen = st.setdefault("above_seen", {})
    if quote_mc is None or quote_mc < level:
        seen[key] = 0
        return False
    seen[key] = seen.get(key, 0) + 1
    return seen[key] >= BREAKOUT_TICKS and vol_up is True and impact_pct <= MAX_IMPACT_PCT


def buy_fires(level_mc, quote_mc, impact_pct):
    return quote_mc is not None and quote_mc <= level_mc and impact_pct <= MAX_IMPACT_PCT


def sell_plan(st, tps, stop, time_stop_h, now, sell_mc, tps_mc=(), stop_mc=0):
    """What to sell now, given the market cap a sell clip would fill at. Returns (reason, raw tokens) or None.
    Order: full exits (stop / insider) first, then take-profit levels, then the time stop."""
    h = held(st)
    if h <= 0 or not st["entry_mc"] or sell_mc is None:
        return None
    if st["exit_all"]:
        return (st["exit_all"], h)
    mult = sell_mc / st["entry_mc"]
    if (stop and mult <= stop) or (stop_mc and sell_mc <= stop_mc):
        return ("stop", h)
    for m, frac in sorted(tps):
        key = "%g" % m
        if key in st["tps"] or mult < m:
            continue
        return ("tp" + key, min(h, int(st["tokens_bought"] * frac)))
    for mc, frac in sorted(tps_mc):                      # absolute market-cap take-profits
        key = "mc%d" % mc
        if key in st["tps"] or sell_mc < mc:
            continue
        return ("tp" + key, min(h, int(st["tokens_bought"] * frac)))
    if (time_stop_h and not st["tps"] and not st["time_stop_done"] and st["first_buy_ts"]
            and now - st["first_buy_ts"] >= time_stop_h * 3600):
        return ("time_stop", st.get("ts_target") or h // 2)
    return None


def insider_alerts(base, now_bal):
    """Accounts whose balance fell >= INSIDER_DROP from their first reading."""
    return [a for a, b in base.items() if b > 0 and now_bal.get(a, b) <= b * (1 - INSIDER_DROP)]


# ---------- io ----------

def http_json(url, payload=None, timeout=10):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json",
                                                          "User-Agent": "brokbuy/1"})
    return json.load(urllib.request.urlopen(req, timeout=timeout))


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh)
    os.replace(tmp, STATE)


def load_state():
    try:
        with open(STATE) as fh:
            st = json.load(fh)
        base = new_state()
        base.update(st)
        return base
    except FileNotFoundError:
        return new_state()


def log(row):
    row["ts"] = time.time()
    with open(LOG, "a") as fh:
        fh.write(json.dumps(row) + "\n")
    print(time.strftime("%H:%M:%S", time.gmtime()), json.dumps(row), flush=True)


class Chain:
    def __init__(self):
        import probe                 # box-only: holds the wallet key and RPC url
        import sandwich as S
        self.S = S
        ex = probe.JitoExecutor()    # same key loading as recover_bags.py / boxdrain.py
        self.kp, self.me = ex.kp, str(ex.me)
        key = os.environ.get("HELIUS_MAIN_KEY") or (urllib.parse.parse_qs(
            urllib.parse.urlparse(str(getattr(S, "RPC", "") or "")).query).get("api-key") or [None])[0]
        if not key:
            sys.exit("ABORT: no Helius key (HELIUS_MAIN_KEY or api-key= in the box RPC url)")
        self.send_url = "https://mainnet.helius-rpc.com/?api-key=" + key
        sup = self.rpc("getTokenSupply", [MINT])["value"]
        self.supply, self.dec = int(sup["amount"]) / 10 ** sup["decimals"], sup["decimals"]

    def rpc(self, method, params):
        return self.S.rpc(method, params)

    def sol_balance(self):
        return (self.rpc("getBalance", [self.me]) or {}).get("value", 0) / 1e9

    def balances(self, accts):
        r = self.rpc("getMultipleAccounts", [accts, {"encoding": "jsonParsed"}]) or {}
        out = {}
        for a, v in zip(accts, r.get("value") or []):
            try:
                out[a] = int(v["data"]["parsed"]["info"]["tokenAmount"]["amount"])
            except Exception:
                pass
        return out

    def send(self, quote):
        from solders.transaction import VersionedTransaction
        body = http_json(JUP + "/swap/v1/swap", {
            "quoteResponse": quote, "userPublicKey": self.me, "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {
                "priorityLevel": "veryHigh", "maxLamports": PRIORITY_MAX_LAMPORTS}}}, timeout=15)
        unsigned = VersionedTransaction.from_bytes(base64.b64decode(body["swapTransaction"]))
        signed = VersionedTransaction(unsigned.message, [self.kp])
        raw, sig = base64.b64encode(bytes(signed)).decode(), str(signed.signatures[0])
        last_valid = body.get("lastValidBlockHeight") or 0
        t0 = time.time()
        while time.time() - t0 < 90:
            try:
                http_json(self.send_url, {"jsonrpc": "2.0", "id": 1, "method": "sendTransaction",
                                          "params": [raw, {"encoding": "base64", "skipPreflight": True,
                                                           "maxRetries": 0}]}, timeout=5)
            except Exception as e:
                print("send error %r" % (e,), flush=True)
            time.sleep(2)
            v = ((self.rpc("getSignatureStatuses", [[sig], {"searchTransactionHistory": True}]) or {})
                 .get("value") or [None])[0]
            if v and v.get("confirmationStatus") in ("confirmed", "finalized"):
                return sig, v.get("err")
            h = (self.rpc("getBlockHeight", []) or 0)
            if last_valid and isinstance(h, int) and h > last_valid:
                break
        return sig, "dropped"

    def deltas(self, sig):
        """(SOL lamports, BROK raw) our wallet gained in the tx (negative = spent)."""
        for _ in range(6):
            tx = self.rpc("getTransaction", [sig, {"encoding": "json", "maxSupportedTransactionVersion": 0,
                                                   "commitment": "confirmed"}])
            if tx and tx.get("meta"):
                m = tx["meta"]
                keys = tx["transaction"]["message"]["accountKeys"]
                i = [str(k) for k in keys].index(self.me) if self.me in [str(k) for k in keys] else 0
                sol = m["postBalances"][i] - m["preBalances"][i]
                def amt(rows):
                    return sum(int(r["uiTokenAmount"]["amount"]) for r in rows or []
                               if r.get("mint") == MINT and r.get("owner") == self.me)
                return sol, amt(m.get("postTokenBalances")) - amt(m.get("preTokenBalances"))
            time.sleep(1)
        return None, None


PAIR = "2hAZAsB63kGThF2BvhoMxoSUGWk8mvkdWudVXGNLLKQ4"     # main Pumpswap BROK/WBTC pool


def vol_rising():
    """True if the main pool's last-5-min volume x 12 >= its last-hour volume (DexScreener); None if unknown."""
    try:
        d = http_json("https://api.dexscreener.com/latest/dex/pairs/solana/" + PAIR)
        p = (d.get("pairs") or [d.get("pair")])[0]
        v = p.get("volume") or {}
        m5, h1 = float(v.get("m5") or 0), float(v.get("h1") or 0)
        return h1 > 0 and m5 * 12 >= h1
    except Exception:
        return None


def jup_quote(inp, out, amount):
    q = http_json(JUP + "/swap/v1/quote?" + urllib.parse.urlencode({
        "inputMint": inp, "outputMint": out, "amount": int(amount), "slippageBps": SLIP_BPS}))
    if "outAmount" not in q:
        raise RuntimeError("quote: %s" % str(q)[:200])
    return q


def sol_usd():
    q = jup_quote(SOL, USDC, 10 ** 9)
    return int(q["outAmount"]) / 1e6


def impact(q):
    """Jupiter's own figure (fraction -> %); unreliable on young tokens, so tick() uses ref_impact as well."""
    return abs(float(q.get("priceImpactPct") or 0)) * 100


def ref_impact(fill_mc, ref_mc, side):
    """% worse than a $20 reference quote: buys pay more, sells get less."""
    if not ref_mc:
        return 0.0
    return max(0.0, (fill_mc / ref_mc - 1) * 100 if side == "buy" else (1 - fill_mc / ref_mc) * 100)


# ---------- main loop ----------

def main(argv):
    args = {}
    it = iter(argv)
    for a in it:
        if a in ("--fire", "--insider-exit", "--status"):
            args[a] = True
        else:
            args[a] = next(it)
    if args.get("--status"):
        st = load_state()
        print(json.dumps(st, indent=1))
        return
    if "--mint" in args and args["--mint"] != MINT:
        sys.exit("ABORT: this script only trades BROK %s" % MINT)
    buys = parse_pairs(args.get("--buy", ""))
    tps = parse_pairs(args.get("--tp", ""))
    above = parse_pairs(args.get("--buy-above", ""))
    tps_mc = parse_pairs(args.get("--tp-mc", ""))
    stop_mc = num(args["--stop-mc"]) if "--stop-mc" in args else 0
    max_usd = float(args.get("--max-usd", "0"))
    stop = float(args.get("--stop", "0"))
    time_stop_h = float(args.get("--time-stop-h", "0"))
    insider_exit = bool(args.get("--insider-exit"))
    armed = bool(args.get("--fire")) and os.environ.get("CONFIRM") == "1"
    if "--buy-now-sol" in args:                       # one market buy of X SOL now (level far above any price)
        sol_now = float(args["--buy-now-sol"])
        usd_now = sol_now * sol_usd()
        buys.append((1e12, usd_now))
        max_usd = max(max_usd, st_usd(load_state()) + usd_now * 1.01)
        print("buy-now: %.4f SOL = $%.2f at the live SOL price" % (sol_now, usd_now), flush=True)
    if (buys or above) and max_usd <= 0:
        sys.exit("ABORT: --max-usd is required with --buy")
    if max_usd > HARD_MAX_USD:
        sys.exit("ABORT: --max-usd %.0f is over the hard cap $%.0f (BROK exit liquidity is ~$150k)"
                 % (max_usd, HARD_MAX_USD))
    if sum(f for _, f in tps) + sum(f for _, f in tps_mc) > 1.0001:
        sys.exit("ABORT: --tp shares add up to more than 1")
    ch = Chain()
    st = load_state()
    print("brokbuy %s  wallet %s  SOL %.4f  BROK supply %.0f  buys %s  above %s  max $%.0f  tp %s  tp-mc %s"
          "  stop-mc %s  stop %s  time-stop %sh"
          "  insider-exit %s  state %s" % ("ARMED" if armed else "DRY RUN (needs --fire + CONFIRM=1)", ch.me,
                                           ch.sol_balance(), ch.supply, buys, above, max_usd, tps, tps_mc,
                                           stop_mc or "-", stop or "-",
                                           time_stop_h or "-", insider_exit, STATE), flush=True)
    if not st["insider_base"]:
        st["insider_base"] = ch.balances(INSIDERS)
        save_state(st)
    while True:
        try:
            tick(ch, st, buys, tps, max_usd, stop, time_stop_h, insider_exit, armed, above, tps_mc, stop_mc)
        except Exception as e:
            log({"ev": "error", "err": repr(e)[:300]})
        time.sleep(POLL_S)


def tick(ch, st, buys, tps, max_usd, stop, time_stop_h, insider_exit, armed, above=(), tps_mc=(), stop_mc=0):
    su = sol_usd()
    scale = 10 ** ch.dec
    # insiders
    bal = ch.balances(INSIDERS)
    hit = insider_alerts(st["insider_base"], bal)
    if hit and sorted(hit) != st.get("insider_alerted"):
        st["insider_alerted"] = sorted(hit)
        save_state(st)
        log({"ev": "insider_alert", "accounts": hit, "base": st["insider_base"], "now": bal})
        if insider_exit and held(st) > 0 and not st["exit_all"]:
            st["exit_all"] = "insider"
            save_state(st)
    # buys (none after an insider alert when --insider-exit is on)
    orders = [] if (st["exit_all"] or (insider_exit and st.get("insider_alerted"))) else buy_orders(st, buys, max_usd, above)
    ref_buy = None
    if orders:
        rl = int(20 / su * 1e9)
        rq = jup_quote(SOL, MINT, rl)
        ref_buy = (rl / 1e9 * su) / (int(rq["outAmount"]) / scale) * ch.supply
    vol_up = vol_rising() if any(o[3] == "above" for o in orders) else None
    for key, level, usd, kind in orders:
        lam = int(usd / su * 1e9)
        spare = int((ch.sol_balance() - KEEP_SOL) * 1e9)
        if lam > spare:
            log({"ev": "skip", "level": level, "why": "wallet SOL short", "need_sol": lam / 1e9,
                 "spare_sol": spare / 1e9})
            continue
        q = jup_quote(SOL, MINT, lam)
        mc = (lam / 1e9 * su) / (int(q["outAmount"]) / scale) * ch.supply
        jimp = impact(q)                              # Jupiter says ~90-100% when it can't value a token: ignore that
        imp = max(ref_impact(mc, ref_buy, "buy"), jimp if jimp < 90 else 0.0)
        if kind == "above":
            fires = breakout_ok(st, key, level, mc, imp, vol_up)
        else:
            fires = buy_fires(level, mc, imp)
        print("buy %s $%.0f (%s USD): quote mc $%.0f impact %.2f%%%s -> %s" % (
            "breakout above" if kind == "above" else "at/below", level, usd, mc, imp,
            "  ticks %d vol_up %s" % (st.get("above_seen", {}).get(key, 0), vol_up) if kind == "above" else "",
            "FIRE" if fires else "wait"), flush=True)
        if not fires:
            continue
        if not armed:
            log({"ev": "would_buy", "level": level, "usd": usd, "mc": mc, "impact": imp})
            continue
        st["attempts"]["b" + key] = st["attempts"].get("b" + key, 0) + 1
        save_state(st)
        sig, err = ch.send(q)
        dsol, dtok = ch.deltas(sig) if not err else (None, None)
        if err or not dtok or dtok <= 0:
            log({"ev": "buy_failed", "level": level, "sig": sig, "err": str(err), "dtok": dtok})
            continue
        spent = -dsol / 1e9 * su
        prev_tok = st["tokens_bought"]
        st["tokens_bought"] += dtok
        st["usd_spent"] += spent
        fill_mc = spent / (dtok / scale) * ch.supply
        st["entry_mc"] = ((st["entry_mc"] or 0) * prev_tok + fill_mc * dtok) / st["tokens_bought"]
        st["first_buy_ts"] = st["first_buy_ts"] or time.time()
        st["levels"][key] = {"sig": sig, "usd": spent, "tokens": dtok, "mc": fill_mc}
        save_state(st)
        log({"ev": "bought", "level": level, "sig": sig, "usd": spent, "tokens": dtok / scale, "fill_mc": fill_mc,
             "entry_mc": st["entry_mc"]})
    # sells (one clip per tick)
    h = held(st)
    if h <= 0:
        return
    smc = lambda qq, n: (int(qq["outAmount"]) / 1e9 * su) / (n / scale) * ch.supply
    ref_tok = max(1, min(h, int(20 / (st["entry_mc"] / ch.supply) * scale)))
    ref_sell = smc(jup_quote(MINT, SOL, ref_tok), ref_tok)
    clip_tok = min(h, max(1, int(CLIP_USD / (ref_sell / ch.supply) * scale)))
    q = jup_quote(MINT, SOL, clip_tok)
    sell_mc = smc(q, clip_tok)
    plan = sell_plan(st, tps, stop, time_stop_h, time.time(), sell_mc, tps_mc, stop_mc)
    print("held %.0f BROK  entry mc $%.0f  sell mc $%.0f (%.2fx)  plan %s" % (
        h / scale, st["entry_mc"], sell_mc, sell_mc / st["entry_mc"], plan), flush=True)
    if not plan:
        return
    reason, want = plan
    if reason == "stop" and not st["exit_all"]:
        st["exit_all"] = "stop"          # once the stop hits, keep selling even if price bounces
    if reason == "time_stop" and not st.get("ts_target"):
        st["ts_target"] = want
    save_state(st)
    amt = min(want, clip_tok)
    if amt != clip_tok:
        q = jup_quote(MINT, SOL, amt)
    simp = ref_impact(smc(q, amt), ref_sell, "sell")
    if simp > MAX_IMPACT_PCT and reason.startswith("tp"):       # exits (stop / insider / time) sell anyway
        log({"ev": "sell_wait", "reason": reason, "impact": simp})
        return
    if not armed:
        log({"ev": "would_sell", "reason": reason, "tokens": amt / scale, "mc": sell_mc})
        return
    sig, err = ch.send(q)
    dsol, dtok = ch.deltas(sig) if not err else (None, None)
    if err or dtok is None or dtok >= 0:
        log({"ev": "sell_failed", "reason": reason, "sig": sig, "err": str(err)})
        return
    st["tokens_sold"] += -dtok
    st["usd_got"] += dsol / 1e9 * su
    # a level is done once its full amount is out (clips continue next tick)
    done = st.setdefault("partial", {})
    done[reason] = done.get(reason, 0) + (-dtok)
    if done[reason] >= want or held(st) <= 0:
        if reason.startswith("tp"):
            st["tps"][reason[2:]] = sig
        elif reason == "time_stop":
            st["time_stop_done"] = True
        elif reason == "stop":
            st["exit_all"] = "stop"
        done.pop(reason, None)
    save_state(st)
    log({"ev": "sold", "reason": reason, "sig": sig, "tokens": -dtok / scale, "usd": dsol / 1e9 * su,
         "held": held(st) / scale})


if __name__ == "__main__":
    main(sys.argv[1:])
