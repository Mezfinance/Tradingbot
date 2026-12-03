cd /data/carry
python -u backtest.py --venue bybit > bt-bybit.out 2>&1
python -u backtest.py --venue bybit --hedge-filter > bt-bybit-hedge.out 2>&1
python -u backtest.py --venue all > bt-all.out 2>&1
echo ALLDONE >> bt-all.out
