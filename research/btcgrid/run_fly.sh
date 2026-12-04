#!/bin/sh
# BTC grid backtest on Fly: fetch prices + funding, then run the backtest with real funding. Output: /data/btcgrid/bt.out
cd /data/btcgrid || exit 1
python -u fetch.py /data/btcgrid > fetch.out 2>&1
python -u backtest.py --prices btc_1h.csv --funding funding.csv > bt.out 2>&1
echo done >> bt.out
