cd /data/carry
python -u basis_check.py --entry 2 --out /data/carry/basis2.jsonl > basis2.out 2>&1
for f in basis.jsonl basis2.jsonl; do
 for args in "--cap-mult 2" "--cap-mult 2 --borrow-floor 1.07" "--cap-mult 2 --capital 250000 --max-usd 50000" "--cap-mult 2 --capital 250000 --max-usd 50000 --borrow-floor 1.07"; do
  echo "######## $f portfolio.py $args"; python -u portfolio.py --file /data/carry/$f $args | tail -n 2; echo
 done
done
echo ALLDONE
