# The production image (docker-compose.prod.yml; see DEPLOYMENT.md). Three stages:
# 1. Node builds the Excalidraw bundle and the server-side drawing exporter.
# 2. Python builds the virtualenv and the Tailwind CSS.
# 3. The runtime image gets the results, plus the Node binary (the exporter runs in Node).

# --- 1. Excalidraw ---------------------------------------------------------------------------
FROM node:24-bookworm-slim AS excalidraw
WORKDIR /app/frontend/excalidraw
COPY frontend/excalidraw/package.json frontend/excalidraw/package-lock.json ./
RUN npm ci
COPY frontend/excalidraw/ ./
# build.mjs writes the browser bundle to ../../theme/static/vendor/excalidraw/ and the exporter to
# dist/. The exporter loads jsdom and Excalidraw's fonts from node_modules at runtime, so keep the
# production dependencies (pruning drops esbuild).
RUN npm run build && npm prune --omit=dev

# --- 2. Python -------------------------------------------------------------------------------
FROM python:3.13-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project
COPY . .
RUN uv sync --locked --no-dev
# `tailwind install` downloads the standalone Tailwind binary into the venv and builds the CSS.
# The binary (~100 MB) is only needed for building, so it's removed afterwards.
RUN DJANGO_SCHEDULER=0 .venv/bin/python manage.py tailwind install \
    && rm -rf .venv/lib/python3.13/site-packages/pytailwindcss/bin

# --- 3. Runtime ------------------------------------------------------------------------------
FROM python:3.13-slim-bookworm
# libstdc++ for Node. Nothing else is needed at runtime.
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 && rm -rf /var/lib/apt/lists/*
COPY --from=excalidraw /usr/local/bin/node /usr/local/bin/node
RUN useradd --create-home --uid 1000 tether && mkdir -p /data/media /app/staticfiles && chown tether:tether /data/media /app/staticfiles
WORKDIR /app
COPY --from=build --chown=tether:tether /app /app
COPY --from=excalidraw --chown=tether:tether /app/theme/static/vendor/excalidraw /app/theme/static/vendor/excalidraw
COPY --from=excalidraw --chown=tether:tether /app/frontend/excalidraw/dist /app/frontend/excalidraw/dist
COPY --from=excalidraw --chown=tether:tether /app/frontend/excalidraw/node_modules /app/frontend/excalidraw/node_modules
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    DJANGO_DEBUG=0 \
    DJANGO_MEDIA_ROOT=/data/media
USER tether
EXPOSE 8000
ENTRYPOINT ["/app/deploy/entrypoint.sh"]
