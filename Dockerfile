FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    COLD_DAIRY_HOST=0.0.0.0 \
    COLD_DAIRY_PORT=8000 \
    COLD_DAIRY_DB_PATH=/app/data/cold_dairy_state.db \
    COLD_DAIRY_POLICY_PATH=/app/configs/dairy_coldchain_policy.json \
    COLD_DAIRY_EXPORT_DIR=/app/data/exports

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data /app/data/exports

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()"

CMD ["python3", "-m", "cold_dairy_recall.server", "--host", "0.0.0.0", "--port", "8000"]
