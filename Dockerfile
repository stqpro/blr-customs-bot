FROM python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt && pip check

RUN addgroup --system appgroup && adduser --system --ingroup appgroup appuser \
    && install -d -o appuser -g appgroup /sqlite_data
COPY --chmod=0644 api.py runtime.py db.py bot.py worker.py ./
USER appuser
HEALTHCHECK --interval=15s --timeout=5s --start-period=60s --retries=3 CMD ["python", "runtime.py"]
