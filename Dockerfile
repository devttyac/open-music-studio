# syntax=docker/dockerfile:1.7

# ==============================================================================
# Stage 1: Frontend Studio SPA Builder (Node 22.14.0 pinned patch tag)
# Production release builds should additionally pin the immutable image digest:
#   FROM node:22.14.0-alpine3.21@sha256:<verified-digest> AS frontend-builder
# ==============================================================================
FROM --platform=$BUILDPLATFORM node:22.14.0-alpine3.21 AS frontend-builder

WORKDIR /frontend
COPY frontend/ ./

RUN mkdir -p /out/dist && \
    if [ -f package.json ]; then \
      if [ -f package-lock.json ]; then \
        npm ci --no-audit --no-fund; \
      else \
        npm install --no-audit --no-fund; \
      fi && \
      npm run build && \
      cp -r dist/. /out/dist/; \
    elif [ -d dist ]; then \
      cp -r dist/. /out/dist/; \
    elif [ -d public ]; then \
      cp -r public/. /out/dist/; \
    fi

# ==============================================================================
# Stage 2: Python 3.12.9 Slim Bookworm Runtime with ffmpeg & Non-Root User
# Production release builds should additionally pin the immutable image digest:
#   FROM python:3.12.9-slim-bookworm@sha256:<verified-digest> AS runtime
# ==============================================================================
FROM python:3.12.9-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    OMS_STATIC_DIR=/app/static \
    WIKI_ROOT=/app/docs/wiki \
    COLAB_WORKER_FILES_DIR=/app/worker \
    STORAGE_ROOT=/app/storage

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 1000 oms && \
    useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin oms

WORKDIR /app

COPY backend/ /app/backend/
COPY docs/wiki/ /app/docs/wiki/
COPY worker/oms_worker.py worker/requirements-gpu.txt worker/requirements-gpu-py313.txt /app/worker/

RUN if [ -f /app/backend/pyproject.toml ]; then \
      pip install --no-cache-dir /app/backend; \
    elif [ -f /app/backend/requirements.txt ]; then \
      pip install --no-cache-dir -r /app/backend/requirements.txt; \
    fi

COPY --from=frontend-builder /out/dist /app/static

RUN mkdir -p /app/data /app/storage && \
    chown -R root:oms /app && \
    chmod -R a-w /app/backend /app/worker /app/static /app/docs && \
    chown -R oms:oms /app/data /app/storage

ENV PYTHONPATH=/app/backend/src:/app/backend

USER oms

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

CMD ["uvicorn", "oms.main:get_asgi_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
