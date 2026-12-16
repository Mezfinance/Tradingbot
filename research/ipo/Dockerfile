# 12-16 MZFq IPO short PAPER book (never trades). Build from this folder: cd research/ipo && fly deploy --ha=false
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir curl_cffi
WORKDIR /app
COPY *.py /app/
# IBKR usa.txt is read straight from ftp2 here; the Mac-only `fly ssh console` fallback is off
ENV IPO_IBKR_FLY="" PYTHONUNBUFFERED=1
CMD ["python3", "-u", "/app/ipo_paper.py", "run", "--dir", "/data/ipo"]
