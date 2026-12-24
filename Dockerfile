FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ACTIVITY_DB_PATH=/var/lib/activity-service/activity.sqlite3

WORKDIR /app
COPY requirements.lock ./
RUN python -m pip install --no-cache-dir --no-deps -r requirements.lock
COPY activity_service/ ./activity_service/
RUN chmod -R a+rX activity_service \
    && groupadd --gid 10001 activity \
    && useradd --uid 10001 --gid activity --no-create-home activity \
    && install -d -o activity -g activity /var/lib/activity-service

USER activity
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/healthz', timeout=2).close()"]
CMD ["python", "-m", "uvicorn", "activity_service.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
