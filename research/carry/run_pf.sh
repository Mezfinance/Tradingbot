cd /data/carry
for args in "" "--borrow-floor 1.07" "--borrow-missing 1.07 --borrow-floor 0.44" "--min-peak 2" "--min-peak 2 --borrow-floor 1.07" "--capital 250000 --max-usd 50000" "--capital 250000 --max-usd 50000 --borrow-floor 1.07"; do
  echo "######## portfolio.py $args"; python -u portfolio.py $args; echo
done
echo ALLDONE
