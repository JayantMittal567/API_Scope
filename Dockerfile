FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8000

WORKDIR /app

COPY pyproject.toml README.md /app/
COPY src/ /app/src/
COPY scripts/backup_cloud.py /app/scripts/backup_cloud.py
COPY scripts/restore_cloud.py /app/scripts/restore_cloud.py
RUN pip install --no-cache-dir . && \
    groupadd --gid 10001 apiscope && \
    useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin apiscope && \
    mkdir -p /app/.apiscope /app/data /var/lib/apiscope && \
    chown -R 10001:10001 /app/.apiscope /app/data /var/lib/apiscope

USER 10001:10001
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 CMD ["python", "-c", "import json, os, urllib.request; port=os.environ.get('PORT', '8000'); opener=urllib.request.build_opener(urllib.request.ProxyHandler({})); response=opener.open('http://127.0.0.1:'+port+'/healthz', timeout=4); body=json.loads(response.read()); raise SystemExit(0 if response.status == 200 and body.get('status') == 'ok' else 1)"]
CMD ["sh", "-c", "exec apiscope serve --host 0.0.0.0 --port ${PORT:-8000} --db /app/.apiscope/history.db"]
