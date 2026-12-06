"""Offline checks of the Strategy 1 expansion venue adapters (research/listings/xvenues.py): window walking,
paging and row parsing against canned API shapes. No network."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "research", "listings"))
import xvenues as X  # noqa: E402

H, D = 3600, 86400
LIST = 1735689600 + 37 * D + 5 * H          # a listing ~2025-02-07 05:00 UTC


def _kl(a, b, step):
    t0 = max(a, LIST - LIST % step)
    return [[t * 1000, "1", "1", "1", str(1 + (t - LIST) / 1e7), "0"] for t in range(t0, b, step) if t >= LIST - LIST % step]


def test_binance_clone_windows_and_first_day(monkeypatch):
    def fake(url, params=None, post=None, tag="?"):
        if url.endswith("exchangeInfo"):
            return {"symbols": [{"baseAsset": "ABC", "quoteAsset": "USDT", "symbol": "ABCUSDT"}]}
        a, b = params["startTime"] // 1000, params["endTime"] // 1000
        return _kl(a, b, D if params["interval"] == "1d" else H)[:1000]
    monkeypatch.setattr(X, "get", fake); monkeypatch.setattr(X.time, "sleep", lambda s: None)
    v = X.MEXC()
    assert v.markets()[0]["symbol"] == "ABCUSDT"
    assert v.first_day("ABCUSDT") == LIST - LIST % D
    assert v.hour_of("ABCUSDT", LIST - LIST % D) == LIST - LIST % H
    rows = v.candles("ABCUSDT", "1h", LIST, LIST + 7 * D)
    assert len(rows) == 7 * 24 and rows[0][0] == LIST - LIST % H


def test_bithumb_pages_back_and_first_day(monkeypatch):
    import datetime as dt
    def fake(url, params=None, post=None, tag="?"):
        step = D if "days" in url else H
        to = X._utc(params["to"].replace(" ", "T")); to -= to % step
        ts = [t for t in range(int(to) - 200 * step, int(to), step) if t >= LIST - LIST % step][::-1]
        return [{"candle_date_time_utc": dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"), "trade_price": 1.0} for t in ts]
    monkeypatch.setattr(X, "get", fake); monkeypatch.setattr(X.time, "sleep", lambda s: None)
    v = X.Bithumb()
    assert v.first_day("KRW-ABC") == LIST - LIST % D
    assert v.hour_of("KRW-ABC", LIST - LIST % D) == LIST - LIST % H


def test_htx_first_day_needs_short_history(monkeypatch):
    rows = [{"id": LIST - LIST % D + i * D, "close": 1} for i in range(30)][::-1]
    monkeypatch.setattr(X, "get", lambda url, params=None, post=None, tag="?": {"data": rows})
    assert X.HTX().first_day("abcusdt") == LIST - LIST % D
    monkeypatch.setattr(X, "get", lambda url, params=None, post=None, tag="?": {"data": rows * 70})   # >= 2000 rows: start unknown
    assert X.HTX().first_day("abcusdt") is None


def test_perp_sources_carry_launch_times(monkeypatch):
    monkeypatch.setattr(X, "get", lambda url, params=None, post=None, tag="?": {"data": [
        {"symbol": "ABC_USDT", "createTime": LIST * 1000}, {"symbol": "ABC_USD", "createTime": 1}]})
    m = X.MEXCPerp().markets()
    assert m == [{"base": "ABC", "quote": "USDT", "symbol": "ABC_USDT", "listed_ts": LIST}]
    assert all(v.kind == "perp" and v.name.endswith("_perp") for v in X.ALL_VENUES if v.kind == "perp")
    assert len({v.name for v in X.ALL_VENUES}) == len(X.ALL_VENUES)
