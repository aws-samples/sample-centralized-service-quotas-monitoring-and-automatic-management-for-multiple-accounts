"""Gunicorn configuration for QuotaWarden production server."""

import os

# Loopback by default: on Lambda the Web Adapter in the same sandbox connects
# to 127.0.0.1, and nothing else can reach the port. Set GUNICORN_BIND_HOST
# (for example to 0.0.0.0 inside a local container) to listen elsewhere.
bind = f"{os.getenv('GUNICORN_BIND_HOST', '127.0.0.1')}:{os.getenv('PORT', '5000')}"


def _scheduler_enabled():
    return os.getenv("ENABLE_SCHEDULER", "true").strip().lower() in ("1", "true", "yes", "on")


# Single-task mode runs the scheduler thread inside the web worker, so it must
# stay at one worker (several workers would each start a scheduler). With the
# separate scheduler (the default) the web tier uses GUNICORN_WORKERS; the
# Lambda web function sets 1 worker and scales out by concurrent instances.
workers = 1 if _scheduler_enabled() else int(os.getenv("GUNICORN_WORKERS", "2"))
threads = int(os.getenv("GUNICORN_THREADS", "8"))
worker_class = "gthread"

# With gthread, timeout is the worker heartbeat limit, not a per-request cap:
# a CSV export streams for minutes (the web Lambda function timeout is 900 s,
# 04-service.yaml) while the worker keeps sending heartbeats.
timeout = 55
graceful_timeout = 30
# Idle keep-alive for the Lambda Web Adapter's connections to gunicorn.
keepalive = 65
# Heartbeat files on tmpfs; the root filesystem is read-only. Lambda has no
# /dev/shm, so the web function sets GUNICORN_WORKER_TMP_DIR=/tmp. gunicorn
# only writes its own unlinked worker heartbeat files here, so B108 does not apply.
worker_tmp_dir = os.getenv("GUNICORN_WORKER_TMP_DIR", "/dev/shm")  # nosec B108

accesslog = "-"
errorlog = "-"
loglevel = os.getenv("LOG_LEVEL", "info")
access_log_format = '%(h)s "%(r)s" %(s)s %(b)s %(L)ss'

proc_name = "quotawarden"
