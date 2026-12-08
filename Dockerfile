FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    APNG_STATIC_DIR=/app/static \
    APNG_SAMPLES_DIR=/app/samples

WORKDIR /app

# 先装依赖，利用 Docker 层缓存。
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码、静态页面与随仓样片（compose 还会以只读卷挂载 ./samples）。
COPY app ./app
COPY static ./static
COPY samples ./samples

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=6 \
    CMD python -c "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5); raise SystemExit(0 if r.status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
