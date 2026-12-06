# Strategy 1 EXPANSION run: the s1_rebuild.sh chain with every listing group kept and every trackable venue added as
# a listing source (adapters in xvenues.py; spot venues + perp-listing sources), same rules, same costs.
# Step 0 = the probe: only venues it marks USABLE (cex/venues_ok.json) go in. Run from an empty working folder holding
# scripts/ = copies of research/listings/*.py. Result: logs/12.txt ('GROUP SUMMARY'); trades cex/s1_trades_all.json.
# Several hours (catalogue of ~30 venues, then prices). Rerunning resumes from the last finished step.
set -x
cd "$(dirname "$0")"
step() { [ -f "done.$1" ] && return 0; python -u scripts/$2 > logs/$1.txt 2>&1 && touch "done.$1" || { echo "FAILED $1"; exit 1; }; }
mkdir -p logs liquid cex
step 0 s1_probe_extra.py
export S1_GROUPS=all
export S1_EXTRA_VENUES=$(python -c "import json;print(','.join(json.load(open('cex/venues_ok.json'))))")
echo "venues: $S1_EXTRA_VENUES"
step 1 bn_list.py
step 2 cex_catalog_all.py
step 3 cex_catalog_b.py
step 4 cex_events.py
step 5 core_only.py
[ -f cex/prices.json ] || echo '{}' > cex/prices.json
step 6 cex_hours.py
step 7 hl_short.py
step 8 cex_prices.py
step 9 perp_venues.py
step 10 venue_funding.py
step 11 venue_capacity.py
step 12 s1_trades.py
echo ALL_DONE
