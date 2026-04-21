# syntax=docker/dockerfile:1

# ---- build stage ----
FROM python:3.14-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir --prefix=/install .

# ---- runtime stage ----
FROM python:3.14-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Create non-root user (uid 1000)
RUN adduser --uid 1000 --disabled-password --gecos "" appuser

WORKDIR /app

# Copy installed packages from builder
COPY --from=builder /install /usr/local

# Copy application source
COPY app/ ./app/

# Persistent volume mount points
RUN mkdir -p /app/secrets /app/logs && \
    chown -R appuser:appuser /app

USER appuser

# SMTP port (internal, mapped in docker-compose)
EXPOSE 8025

CMD ["python", "-m", "app.main"]
