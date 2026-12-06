"""Shared settings for the Strategy 1 rebuild chain (s1_rebuild.sh / s1_expand.sh).
Defaults reproduce the original core rebuild; the expansion run sets the env vars below.
  S1_GROUPS=all            keep every (kind, exchange) group instead of the four traded ones
  S1_EXTRA_VENUES=a,b      extra listing venues (names in xvenues.REGISTRY; s1_expand.sh fills it from the probe)
  S1_CA=path               CA bundle (default: the research sandbox's, else the system store)"""
import os
_SANDBOX_CA = "/root/.ccr/ca-bundle.crt"
CA = os.environ.get("S1_CA") or (_SANDBOX_CA if os.path.exists(_SANDBOX_CA) else True)
CORE = {("B", "upbit"), ("B", "coinbase"), ("B", "binance"), ("A", "upbit")}
ALL = os.environ.get("S1_GROUPS", "core").lower() == "all"
EXTRA = [v.strip().lower() for v in os.environ.get("S1_EXTRA_VENUES", "").split(",") if v.strip()]


def wanted(kind: str, exchange: str) -> bool:
    return ALL or (kind, exchange) in CORE
