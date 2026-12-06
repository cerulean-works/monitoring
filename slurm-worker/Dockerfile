# slurm-worker image
FROM python:3.13-slim
RUN useradd -r -u 10001 worker && mkdir /data && chown worker /data
WORKDIR /app
COPY slurm_exporter.py worker.py ./
USER worker
ENV PYTHONDONTWRITEBYTECODE=1
# 9342: ingest (route the proxy here), 9343: /metrics (internal only)
EXPOSE 9342 9343
HEALTHCHECK --interval=30s --timeout=5s CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9343/healthz', timeout=3)"]
CMD ["python3", "-u", "worker.py"]
