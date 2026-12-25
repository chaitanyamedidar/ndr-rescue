FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY web ./web
# /data is where a persistent disk should be mounted so conversations survive a restart.
ENV DB_PATH=/data/ndr.db LOG_PATH=/data/logs/app.jsonl PORT=8000
RUN mkdir -p /data/logs
EXPOSE 8000
# One worker on purpose: the per-conversation and per-shipment locks live in this process.
CMD ["sh", "-c", "uvicorn app.api.main:app_factory --factory --host 0.0.0.0 --port ${PORT} --workers 1"]
