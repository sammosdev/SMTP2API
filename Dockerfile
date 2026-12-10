# syntax=docker/dockerfile:1

# ---- build stage ----
FROM python:3.14-slim-bookworm AS builder

ARG VERSION=0.0.0.dev0

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}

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

ARG VERSION=0.0.0.dev0
ARG REVISION=""
ARG SOURCE="https://github.com/sammosdev/SMTP2API"

LABEL org.opencontainers.image.title="SMTP2API" \
      org.opencontainers.image.description="SMTP-to-Gmail API bridge" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.source="${SOURCE}"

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
