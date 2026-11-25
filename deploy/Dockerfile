# syntax=docker/dockerfile:1.6

# =============================================================================
# QuotaWarden — Production Container
# =============================================================================
# Build context MUST be the repo root:
#   docker build -f deploy/Dockerfile -t quotawarden .
# =============================================================================

# Base image: python:3.12-slim, pinned by index digest so rebuilds are
# reproducible. To refresh, get an anonymous token from
#   https://public.ecr.aws/token/?scope=repository:docker/library/python:pull
# then send HEAD to
#   https://public.ecr.aws/v2/docker/library/python/manifests/3.12-slim
# (Accept: application/vnd.oci.image.index.v1+json) and copy the
# docker-content-digest header into both FROM lines.
FROM public.ecr.aws/docker/library/python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

# Install build deps
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

# Install the pinned runtime requirements only (better layer caching).
# Test tools are in requirements-dev.txt and never enter the image.
COPY dashboard/requirements.txt ./
RUN pip install --prefix=/install -r requirements.txt

# AWS Lambda Web Adapter (the web function runs this image on Lambda). Pinned
# by index digest; refresh it the same way as python above, with the token
# scope repository:awsguru/aws-lambda-adapter:pull and the manifest URL
#   https://public.ecr.aws/v2/awsguru/aws-lambda-adapter/manifests/1.1.0
FROM public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0@sha256:17cfd08eff1dfea3f6a9a1e9c65fdac80aa4919b6085e746615530f43f57d2f1 AS lambda-adapter
# =============================================================================
# Runtime stage
# =============================================================================
FROM public.ecr.aws/docker/library/python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/install/bin:$PATH \
    PYTHONPATH=/install/lib/python3.12/site-packages \
    PORT=5000 \
    FLASK_DEBUG=false \
    FLASK_HOST=0.0.0.0 \
    FLASK_PORT=5000 \
    AWS_REGION=us-east-1

WORKDIR /app

# Copy installed Python packages from builder
COPY --from=builder /install /install
RUN python -m pip check

# Copy application code
COPY dashboard/app/ ./app/
COPY dashboard/run.py ./
COPY deploy/wsgi.py ./
COPY deploy/secret_env.py ./
COPY deploy/gunicorn.conf.py ./
COPY deploy/scheduler_worker.py ./
COPY THIRD-PARTY-LICENSES ./
# Lambda extension: forwards API Gateway requests to gunicorn on 127.0.0.1.
# Lambda starts extensions from /opt/extensions; on ECS (the scheduler task)
# the file is never run.
COPY --from=lambda-adapter /lambda-adapter /opt/extensions/lambda-adapter

# Create non-root user. The task runs with a read-only root filesystem; /tmp
# is a task volume (04-service.yaml), and Fargate copies this directory's
# mode (1777) into it so uid 10001 can write there.
# Lambda ignores USER and runs the web function as its own uid, so the code
# must be world-readable: COPY keeps the build machine's file modes, and a
# 0600 file there was a 500 on Lambda (Permission denied).
RUN useradd --create-home --shell /bin/bash --uid 10001 app \
    && chown -R app:app /app \
    && chmod -R a+rX,go-w /app \
    && chmod 1777 /tmp
VOLUME ["/tmp"]
USER app

EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/api/v1/health').read()" || exit 1

CMD ["gunicorn", "--config", "gunicorn.conf.py", "wsgi:app"]
