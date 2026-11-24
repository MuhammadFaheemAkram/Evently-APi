# ---------------------------------------------------------------------------
# Evently API image (Phase 7). ONE image, run as several services by
# docker-compose.yml: api, worker, migrate, push (the fake provider).
#
# NOT TESTED: Docker isn't installed on the machine this was written on.
# Every command below is the same one used and measured locally, but the image
# itself has never been built. Build and run it before trusting it.
# ---------------------------------------------------------------------------
FROM python:3.15-slim

# No .pyc files in the image; logs go straight to `docker logs` (no buffering).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies FIRST, in their own layer: code changes don't reinstall them.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini .
COPY scripts ./scripts

# Never run as root inside the container.
RUN useradd --create-home evently
USER evently

EXPOSE 8002

# The default command is the API. docker-compose.yml overrides it for the
# worker, the migration and the fake push provider.
#   --workers 4                     4 processes = 4 CPU cores (Phase 5/7 measurements)
#   --timeout-graceful-shutdown 10  open live streams (SSE) never end by
#                                   themselves; without this, a stop waits
#                                   forever (measured: still running after 25 s)
#   --proxy-headers                 trust X-Forwarded-For from the load balancer
#                                   in front (rate limiting by IP, Phase 7)
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8002", \
     "--workers", "4", "--timeout-graceful-shutdown", "10", "--proxy-headers"]
