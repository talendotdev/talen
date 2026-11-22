# tether

Async Django project served over ASGI with [uvicorn](https://www.uvicorn.org/).

## Stack

- [django-tailwind](https://django-tailwind.readthedocs.io/) with Tailwind CSS v4, using the standalone CLI (no Node.js). The `theme` app holds the styles and `base.html`.
- [django-browser-reload](https://github.com/adamchainz/django-browser-reload) refreshes the browser when templates, CSS or Python files change.
- [django-cotton](https://django-cotton.com/) components live in `templates/cotton/` and are used as `<c-button>`.
- [django-htmx](https://django-htmx.readthedocs.io/) provides `request.htmx` and serves htmx 2 through `{% htmx_script %}`.
- [django-debug-toolbar](https://django-debug-toolbar.readthedocs.io/) is a dev dependency. It loads only when `DEBUG` is on and tests aren't running.

## Setup

Requires Docker for the development database.

```sh
docker compose -f docker-compose.dev.yml up -d --wait   # Postgres on 127.0.0.1:5432
uv sync
uv run manage.py migrate
uv run manage.py tailwind install   # downloads the Tailwind binary and builds the CSS
```

## Run

```sh
uv run manage.py tailwind dev
```

This uses honcho to start the two processes in `Procfile.tailwind`:

- uvicorn with `--reload`, which restarts on `.py`, `.html` and compiled CSS changes
- the Tailwind watcher

The server listens on http://127.0.0.1:8000.

Browser reload works by restarting the server. django-browser-reload normally hooks into the `runserver` autoreloader, which uvicorn doesn't use. Each uvicorn restart gives the app a new version ID, and the browser reloads when it sees that ID change. Don't switch to `manage.py runserver`: it uses WSGI and runs async views through a sync adapter.

## Deploy

```sh
uv sync --no-dev
uv run manage.py tailwind build
uv run manage.py collectstatic --no-input
DJANGO_DEBUG=0 uv run uvicorn tether.asgi:application
```

The built CSS (`theme/static/css/dist/`) is gitignored, so build it as part of the deploy.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | insecure dev key | Secret key; set this in production |
| `DJANGO_DEBUG` | `1` | `1` enables debug mode, browser reload and the debug toolbar |
| `DJANGO_ALLOWED_HOSTS` | empty | Comma-separated host names |
| `DATABASE_URL` | `postgres://tether:tether@127.0.0.1:5432/tether` | Database connection |
| `TETHER_DB_PORT` | `5432` | Host port for the dev Postgres container (update `DATABASE_URL` to match) |
