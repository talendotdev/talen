# Configuration

## Environment variables

`tether/settings.py` reads these. The defaults suit local development.

| Variable | Default | Effect |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | insecure dev key, debug mode only | Required when `DJANGO_DEBUG=0`: startup fails without it, since the dev key is public |
| `DJANGO_DEBUG` | `1` | Anything except `1` turns debug off, along with all dev-only tooling |
| `DJANGO_ALLOWED_HOSTS` | empty | Comma-separated. Must be set when debug is off |
| `DJANGO_SECURE_COOKIES` | `0` | `1` sends session and CSRF cookies over HTTPS only. `docker-compose.prod.yml` turns it on |
| `DJANGO_HSTS_SECONDS` | `0` | `SECURE_HSTS_SECONDS`. Browsers remember it, so only raise it once HTTPS works for good |
| `DJANGO_EMAIL_HOST`, `_PORT`, `_USER`, `_PASSWORD`, `_TLS` | `localhost`, `587`, empty, empty, `1` | SMTP for outgoing email when debug is off (debug prints email to the console). Nothing sends email yet |
| `DJANGO_DEFAULT_FROM_EMAIL` | `webmaster@localhost` | Sender address for that email |
| `DATABASE_URL` | `postgres://tether:tether@127.0.0.1:5432/tether` | Any URL that [dj-database-url](https://github.com/jazzband/dj-database-url) accepts |
| `DJANGO_MEDIA_ROOT` | `media/` in the repo | Where uploaded files are stored (gitignored). Back it up with the database: rows point at files there |
| `DJANGO_MAX_UPLOAD_MB` | `25` | Largest upload, in MB. A reverse proxy in front must allow request bodies at least this big |
| `DJANGO_DB_POOL_SIZE` | `20` | Most Postgres connections the app process keeps (its pool) |
| `DJANGO_TEST_DB_NAME` | `test_tether` | The database `manage.py test` creates. Give parallel test runs (several agents in one checkout) different names |
| `DJANGO_API_RATE_LIMITING` | `1` | `0` turns off the agent API's per-token rate limits. Per-bucket sizes are the `API_RATE_LIMITS` setting (see `api/ratelimit.py`) |
| `DJANGO_LINK_PREVIEWS` | `1` (`0` in tests) | `0` stops fetching linked pages for message previews (chat.embeds). The server must be able to reach the internet for them |
| `DJANGO_SCHEDULER` | `1` (`0` in tests) | `0` stops the scheduler (lease warnings and expiries, event log pruning; `chat/scheduler.py`), which the ASGI lifespan starts. With several server processes each runs one; the updates are conditional so events still go out once |
| `DJANGO_SCHEDULER_SECONDS` | `30` | Seconds between scheduler passes |
| `DJANGO_LEASE_WARNING_MINUTES` | `5` | How long before a task's lease ends its holder gets `task.lease_expiring` |
| `TETHER_DB_PORT` | `5432` | Read by `docker-compose.dev.yml` only. Host port for the dev Postgres |
| `TETHER_DOMAIN`, `TETHER_SITE`, `TETHER_TRUSTED_PROXIES`, `TETHER_HTTP_PORT`, `TETHER_HTTPS_PORT`, `POSTGRES_PASSWORD` | see `.env.example` | Read by `docker-compose.prod.yml` only (from `.env`): the public host name, what Caddy serves, whose forwarded headers it trusts, its host ports, the database password |

## Database

PostgreSQL 18, through psycopg 3. There's no SQLite fallback: Postgres features (such as `LISTEN/NOTIFY` for live updates) are fair game.

- `docker-compose.dev.yml` runs Postgres on `127.0.0.1:5432` with user, password and database all set to `tether`. The data lives in the `tether_pgdata` volume.
  - Start: `docker compose -f docker-compose.dev.yml up -d --wait`
  - Stop: `docker compose -f docker-compose.dev.yml down`. Add `-v` to also delete the data.
  - psql: `docker compose -f docker-compose.dev.yml exec db psql -U tether`
- The compose file sets `name: tether`, so **every checkout, including T3 worktrees, shares one container and one database**. Migrations from one worktree are visible in all of them. If a branch needs its own database, give it a different `DATABASE_URL` (a new database in the same container is enough: `docker compose -f docker-compose.dev.yml exec db createdb -U tether <name>`).
- Port 5432 can be taken by another Postgres. Set `TETHER_DB_PORT` for compose and change the port in `DATABASE_URL` to match.
- Tests create and drop a `test_tether` database. The `tether` role is a superuser in the container, so this works out of the box.
- Connections come from Django's psycopg pool (`OPTIONS['pool']`, off in tests), because opening one took about 25 ms of every request. `DJANGO_DB_POOL_SIZE` caps it per process (default 20; keep it under Postgres `max_connections`). `CONN_MAX_AGE` stays 0: the pool requires it.
- **Pitfall: anything that waits a long time, or runs outside a request, must `await release_db()`** (`tether/db.py`). Otherwise it keeps its connection, and once the pool is empty every request waits 10 s and fails. The event streams, the long poll, the scheduler and link-preview fetches do this.

## Dev-only tooling

The settings add django-browser-reload and django-debug-toolbar only when `DEBUG` is on. `tether/urls.py` adds their URLs only when the app is in `INSTALLED_APPS`. Follow the same pattern for any new dev tool:

- Install it as a dev dependency with `uv add --dev`. It's missing after `uv sync --no-dev`, so check for it with `find_spec(...)` before adding it to settings.
- Also skip it when `TESTING` is true (set from `sys.argv` and `PYTEST_VERSION`). The debug toolbar is skipped in tests this way.
- Register its URLs based on `INSTALLED_APPS`, not on `DEBUG`, so that the URLconf and settings never disagree.

django-browser-reload is a regular dependency (django-tailwind's `reload` extra), but its middleware and URLs are still added only when `DEBUG` is on.

## Async

- Uvicorn serves `ASGI_APPLICATION = 'tether.asgi.application'`. There's no WSGI entry point: `wsgi.py` was deleted on purpose.
- Any middleware you add should support async (`async_capable = True`, or the `sync_and_async_middleware` decorator). Each sync-only middleware in the chain makes Django switch threads on every request.

## Deployment

The steps are in [`DEPLOYMENT.md`](../DEPLOYMENT.md) (development and production, written so an agent can follow them). Production is `docker-compose.prod.yml`: Postgres, the app image (`Dockerfile`) and Caddy in front. These are the decisions behind it and what went wrong on the way:

- **Static files: Caddy serves them, not the app.** The app container runs `collectstatic --clear` into the `static` volume on every start (`deploy/entrypoint.sh`), and Caddy serves that volume at `/static/`. Collecting at start rather than at build is deliberate: a named volume keeps its old contents when the image changes, so files baked into the image would never update. WhiteNoise was the alternative, but its middleware is sync-only (see Async below).
- **Uploads aren't served by Caddy.** They go through `chat.uploads.upload_file`, which checks who may see them. Don't add a `/media/` route to the Caddyfile.
- **HTTPS detection comes from uvicorn, not Django.** uvicorn runs with `--proxy-headers --forwarded-allow-ips '*'`, so the ASGI scope's scheme and client address come from Caddy's `X-Forwarded-Proto` and `X-Forwarded-For`. Django then sees `https` without `SECURE_PROXY_SSL_HEADER`, and the API's per-IP "auth" rate limit sees real addresses. Trusting every address is only safe because the app's port isn't published: only Caddy reaches it. Without the scheme, Django's CSRF origin check (Origin `https://…` against an `http` request) refuses every form post.
- **A proxy in front of Caddy** must have its forwarded headers trusted by Caddy (`TETHER_TRUSTED_PROXIES`, `trusted_proxies` in `deploy/Caddyfile`). Otherwise Caddy replaces `X-Forwarded-Proto` with its own `http`, and logins fail with 403. It defaults to loopback only, so clients on the internet can't spoof the headers.
- **One process.** No `--workers`, and never scale the app service. The live hub (`chat/live.py`) and `@here` presence are in memory.
- **No BuildKit needed.** The Dockerfile has no `RUN --mount` cache mounts, because the legacy builder (still the default on some Docker installs) rejects them.
- **Node in the runtime image.** The drawing exporter (`frontend/excalidraw/dist/export.mjs`) runs in Node and loads jsdom and Excalidraw's fonts from `frontend/excalidraw/node_modules` at runtime, so the image keeps the production `node_modules` (`npm prune --omit=dev`) and copies the `node` binary from the Node stage. The Tailwind binary is deleted after building the CSS (about 100 MB).
- **`manage.py check --deploy`** in the container reports two expected warnings: `SECURE_SSL_REDIRECT` (Caddy redirects HTTP to HTTPS) and HSTS (off until `DJANGO_HSTS_SECONDS` is set). The email check passes because debug-off uses SMTP.
- **Backups:** `pg_dump -Fc` through `docker compose exec -T` and `pg_restore` reading stdin work. `pg_restore --list /dev/stdin` doesn't: it fails with "did not find magic string", so give `pg_restore` no file argument.
