import importlib.util
import os


def _load():
    spec = importlib.util.spec_from_file_location(
        "ratecheck", os.path.join(os.path.dirname(__file__), "..", "deploy", "box-patches", "ratecheck.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_ratecheck_pass_and_fail():
    rc = _load()
    a = [{"t": 60 * i + 1, "rps": 4.0, "requests": 240, "http": {"200": 240}, "rts_calls": 100, "rts_errors": 0,
          "rts_credits": 10, "rts_state": {"ready": 3}} for i in range(25)]
    l_ = [{"t": 60 * i + 2, "rps": 2.5, "requests": 150, "http": {"200": 150}, "calls": {"getMultipleAccounts": 150}}
          for i in range(25)]
    out = []
    assert rc.check(a, l_, 10 ** 6, out=out.append) is True
    a[3]["http"] = {"200": 230, "429": 10}
    a[-1]["rts_state"] = {"error": 1}
    out = []
    assert rc.check(a, l_, 10 ** 6, out=out.append) is False
    assert any("FAIL  HTTP 429 = 0" in x for x in out) and any("FAIL  no curve" in x for x in out)
