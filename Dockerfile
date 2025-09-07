FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

RUN addgroup --system appgroup && adduser --system --ingroup appgroup appuser

COPY . /app

RUN mkdir -p /app/logs && chown -R appuser:appgroup /app/logs

USER appuser
