# Reflow API. Runs as a normal long-lived process, not a serverless
# function: the audit log and idempotency ledger are SQLite files, so state
# only survives restarts when /data is a mounted volume.
FROM python:3.15-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Mount a persistent volume here and point DATABASE_URL at it.
RUN useradd --create-home --uid 10001 reflow && mkdir -p /data && chown reflow /data
ENV DATABASE_URL=sqlite:////data/recovery.db
USER reflow

EXPOSE 8000
# exec, so SIGTERM reaches uvicorn and shutdown is graceful.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
