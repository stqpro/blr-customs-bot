FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

RUN addgroup --system appgroup && adduser --system --ingroup appgroup appuser

COPY . /app

RUN mkdir -p /logs && chown -R appuser:appgroup /logs

RUN mkdir -p /sqlite_data && chown -R appuser:appgroup /sqlite_data

USER appuser
