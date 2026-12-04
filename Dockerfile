FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    CUSTOMS_DB_PATH=/app/runtime/tariff_bulletin.sqlite3 \
    CUSTOMS_SNAPSHOT_DIR=/app/runtime/snapshots \
    CUSTOMS_PORT=18324

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/runtime/snapshots

EXPOSE 18324

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18324/healthz', timeout=2).read()"

CMD ["python3", "-m", "customs_hs_bulletin", "serve", "--host", "0.0.0.0", "--port", "18324"]
