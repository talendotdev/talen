#!/bin/sh
# Starts the production app container (Dockerfile, docker-compose.prod.yml). Migrates, copies the
# static files into the volume Caddy serves them from, then runs uvicorn.
set -eu

python manage.py migrate --no-input
# --clear: the static volume outlives the image, so drop files from the previous version.
python manage.py collectstatic --no-input --clear -v 0

# One process only: live updates go through an in-process hub (chat/live.py), so a second worker
# would miss the first one's events. --proxy-headers takes the client address and https scheme
# from Caddy's X-Forwarded-* headers; trusting every address is safe because this port is only
# reachable on the compose network.
exec uvicorn tether.asgi:application \
    --host 0.0.0.0 --port 8000 \
    --proxy-headers --forwarded-allow-ips '*' \
    --timeout-graceful-shutdown 10 \
    --no-server-header
