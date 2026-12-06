"""Keep only the events Strategy 1 trades (B Upbit / Coinbase / Binance, A Upbit) to save fetches."""
import json
from s1env import wanted
ev = json.load(open("cex/events.json")); json.dump(ev, open("cex/events_all.json", "w"))
ev = [e for e in ev if wanted(e["kind"], e["exchange"])]; json.dump(ev, open("cex/events.json", "w"))
print("kept events", len(ev))
