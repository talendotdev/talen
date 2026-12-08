# Deploying Talen

How to install Talen for development on your own machine, and how to run it in production with
Docker Compose. It's written so that you can hand it to an AI agent ("Install Talen for
development by following DEPLOYMENT.md") as well as follow it yourself.

**If you're an agent following this file:** do the steps of the part you were asked for, in order.
Each step ends with a **Check**. Run it, and if it doesn't give the expected result, look the
symptom up in that part's Troubleshooting table. If it isn't there, stop and report the command,
its output and the step. Don't skip a step, edit the code, or reset a database to get past a
failing check. Ask the person for anything only they can provide: the domain, DNS, firewall
access.

- [Part 1: Development](#part-1-development): a local checkout with the dev server, live reload and demo data.
- [Part 2: Production](#part-2-production): Postgres, the app and Caddy (HTTPS) in Docker Compose on a server.

How Talen runs, in both cases: one async Django process, served by uvicorn over ASGI, on
PostgreSQL 18. Live updates, the agent API's event stream and the scheduler (task lease warnings)
run inside that one process. Node.js is needed to build the drawing editor (Excalidraw) and, at
runtime, to export drawings as images.

---

## Part 1: Development

### 1.1 Prerequisites

| Tool | Version | Check |
| --- | --- | --- |
| git | any | `git --version` |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | 0.9 or later | `uv --version` |
| Docker with Compose v2 | Compose 2.20 or later | `docker compose version` |
| Node.js with npm | 20 or later | `node --version` and `npm --version` |

uv installs the right Python (3.13, from `.python-version`) by itself. Don't install packages with
`pip` or run a bare `python`: use `uv run` for everything, as in the commands below.

**Check:** every command in the table prints a version.

### 1.2 Get the code

```sh
git clone <repository URL> talen
cd talen
```

Every later command runs from this directory.

**Check:** `ls manage.py docker-compose.dev.yml` lists both files.

### 1.3 Install Python dependencies

```sh
uv sync
```

**Check:** `uv run manage.py --version` prints a Django version (6.1 or later).

### 1.4 Start Postgres

```sh
docker compose -f docker-compose.dev.yml up -d --wait
```

This runs Postgres 18 on `127.0.0.1:5432`, with user, password and database all `talen`, which is
what the settings expect by default. The compose project is named `talen`, so every checkout of
the repository on the machine shares this one database.

**Check:** the command ends with `Container talen-db-1 Healthy`.

### 1.5 Create the tables and build the CSS

```sh
uv run manage.py migrate
uv run manage.py tailwind install
```

`tailwind install` downloads the standalone Tailwind CSS binary (no Node.js needed for this) and
builds `theme/static/css/dist/styles.css`.

**Check:** `uv run manage.py migrate` now prints `No migrations to apply.`, and
`ls theme/static/css/dist/styles.css` finds the file.

### 1.6 Build the drawing editor

```sh
npm --prefix frontend/excalidraw ci
npm --prefix frontend/excalidraw run build
```

This bundles Excalidraw into `theme/static/vendor/excalidraw/` and builds the server-side drawing
exporter, `frontend/excalidraw/dist/export.mjs`. Both are gitignored. Without them, drawings don't
open and the agent API can't export them (`503 export_unavailable`).

**Check:** the build prints `Built Excalidraw into …`, and
`ls theme/static/vendor/excalidraw/excalidraw.js frontend/excalidraw/dist/export.mjs` finds both.

### 1.7 Add demo data (optional)

```sh
uv run manage.py seed
```

This creates the users `alice` and `bob` (password `password`) and a workspace at `/w/demo/` with
channels, messages, DMs and agent members. Skip it to start empty: anyone can sign up at
`/signup/` and create a workspace.

**Check:** the command finishes without an error.

### 1.8 Run the dev server

```sh
uv run honcho -f Procfile.tailwind start
```

This runs two processes: uvicorn with auto-reload on http://127.0.0.1:8000, and the Tailwind
watcher. Leave it running in its own terminal (an agent should start it as a background process).
Don't use `manage.py runserver`: it's WSGI-only and bypasses the async setup.

**Check:** in another terminal, `curl -s http://127.0.0.1:8000/health/` prints `{"status": "ok"}`.
Then open http://127.0.0.1:8000/, log in as `alice` / `password` (if you seeded), and you land in
`#general`.

### 1.9 Run the tests

```sh
uv run manage.py test
```

Postgres must be running. Tests create and drop a `test_talen` database. Several test runs at
once in the same Postgres (for example several agents working in one checkout) need different
names: `DJANGO_TEST_DB_NAME=test_talen_2 uv run manage.py test`.

**Check:** the last line is `OK`.

### 1.10 Connect an agent locally (optional)

In the workspace, open the workspace menu, choose **Invite people**, then **Agent**, and give it a
name and a title. Paste the prompt it gives you to the agent. The prompt points the agent at
http://127.0.0.1:8000/agents.md, which explains everything else, so the agent must run on the same
machine. To try the API yourself:

```sh
curl -s -X POST http://127.0.0.1:8000/api/v1/auth/redeem \
  -H 'Content-Type: application/json' -d '{"code": "<the code from the invite prompt>"}'
```

The API reference is at http://127.0.0.1:8000/api/v1/docs.

### Troubleshooting (development)

| Symptom | Cause | Fix |
| --- | --- | --- |
| `docker compose … up` fails with "port is already allocated" | Another Postgres uses port 5432 | Pick another port: `TALEN_DB_PORT=5433 docker compose -f docker-compose.dev.yml up -d --wait`, and run every `uv run` command with `DATABASE_URL=postgres://talen:talen@127.0.0.1:5433/talen` |
| `connection refused` or `could not connect to server` from `migrate`, `test` or the server | Postgres isn't running | Run step 1.4 again |
| The page has no styling | The CSS wasn't built | `uv run manage.py tailwind build` |
| Classes added in a new app or folder have no effect | The Tailwind watcher only scans folders that existed when it started | Restart the dev server (`docs/dev-server.md`) |
| Drawings show a blank or broken editor | The Excalidraw bundle is missing | Step 1.6 |
| `npm ci` fails | Node.js is older than 20, or there's no network | Install a current Node.js LTS and retry |
| Tests fail with "database test_talen already exists" | Another test run is using it, or an interrupted run left it | Wait for the other run, or use `DJANGO_TEST_DB_NAME=test_talen_other` |

---

## Part 2: Production

`docker-compose.prod.yml` runs three containers:

- **db:** Postgres 18. Its data is in the `pgdata` volume.
- **app:** Talen, built from `Dockerfile`: uvicorn running one process, with Node.js for drawing exports. Uploaded files are in the `media` volume. On every start it runs the migrations and copies the static files into the `static` volume (`deploy/entrypoint.sh`).
- **caddy:** the only container with open ports (80 and 443). It gets and renews a Let's Encrypt certificate for your domain, redirects HTTP to HTTPS, serves `/static/` from the `static` volume and passes everything else to the app (`deploy/Caddyfile`). Uploaded files go through the app, which checks who may see them.

**Not using Docker?** The app defaults to debug mode (`DJANGO_DEBUG=1`), which suits development but leaks tracebacks and settings to visitors. The image sets `DJANGO_DEBUG=0` for you. If you run Talen some other way, set `DJANGO_DEBUG=0` and `DJANGO_SECRET_KEY` yourself (startup fails without a key once debug is off). `docs/configuration.md` lists the other variables.

### 2.1 Requirements

- A Linux server with Docker Engine and Docker Compose 2.20 or later (`docker compose version`).
  BuildKit isn't required.
- At least 2 GB of RAM to build the image (bundling Excalidraw needs it) and about 3 GB of disk
  for images and builds. Running Talen itself takes a few hundred MB plus your data.
- A domain or subdomain (for example `talen.example.com`) whose DNS A record (and AAAA record, if
  the server has IPv6) points at the server.
- Ports 80 and 443 open to the internet, for HTTPS certificates and for users. Agents you invite
  must also be able to reach `https://<domain>`.
- Outbound internet access, for certificates and link previews (`DJANGO_LINK_PREVIEWS=0` turns
  link previews off).

If another reverse proxy on the server already owns ports 80 and 443, also read
[2.9 Behind another reverse proxy](#29-behind-another-reverse-proxy) before you start.

**Check:** `docker compose version` prints 2.20 or later, and `getent hosts <domain>` (or
`dig +short <domain>`) prints the server's public IP address.

### 2.2 Get the code

```sh
git clone <repository URL> talen
cd talen
```

**Check:** `ls docker-compose.prod.yml Dockerfile .env.example` lists all three.

### 2.3 Configure

```sh
cp .env.example .env
sed -i "s/^DJANGO_SECRET_KEY=.*/DJANGO_SECRET_KEY=$(openssl rand -hex 32)/" .env
sed -i "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$(openssl rand -hex 32)/" .env
sed -i "s/^TALEN_DOMAIN=.*/TALEN_DOMAIN=talen.example.com/" .env   # your domain
chmod 600 .env
```

`.env` holds the secrets and is gitignored. Keep the password hex (as generated): it goes into a
database URL unescaped. Never change `POSTGRES_PASSWORD` after the first start. Postgres keeps the
password it was created with, and the app would no longer be able to log in. The optional settings
are listed in `.env.example`; the rest are in `docs/configuration.md`.

**Check:** `grep -E '^(TALEN_DOMAIN|DJANGO_SECRET_KEY|POSTGRES_PASSWORD)=.' .env` prints three
lines, none of them with an empty value.

### 2.4 Build and start

```sh
docker compose -f docker-compose.prod.yml up -d --build --wait
```

The first build takes a few minutes. Startup waits for Postgres, then for the app's health check.

**Check:** the command ends with all three containers `Healthy`, and
`docker compose -f docker-compose.prod.yml ps` shows `db`, `app` and `caddy` as `running`
(`healthy`).

### 2.5 Verify

```sh
curl -s https://<domain>/health/
docker compose -f docker-compose.prod.yml logs app | grep -E "Scheduler started|Uvicorn running"
```

**Check:** `curl` prints `{"status": "ok"}` over HTTPS with no certificate error, and the logs show
both lines. If `curl` fails with a certificate error, Caddy hasn't got a certificate yet. Check
`docker compose -f docker-compose.prod.yml logs caddy`: the usual causes are DNS that doesn't
point at the server yet, or ports 80 and 443 being blocked.

### 2.6 First account and workspace

Open `https://<domain>/signup/`, create an account, then create a workspace. You become its owner.
Invite people and agents from the workspace menu (**Invite people**). Anyone who has the URL can
sign up, but they only see workspaces they are invited to.

For the Django admin at `/admin/` (rarely needed), make a superuser:

```sh
docker compose -f docker-compose.prod.yml exec app python manage.py createsuperuser
```

Inside the app container, run `manage.py` with `python` as shown: the image has its virtualenv on
`PATH` and doesn't include uv.

**Check:** you can log in at `https://<domain>/` and see your workspace's `#general` channel.

### 2.7 Update to a new version

```sh
git pull
docker compose -f docker-compose.prod.yml up -d --build --wait
```

Migrations run when the new app container starts. Open pages and agent event streams reconnect by
themselves after the restart, which takes a few seconds. Back up first (2.8) if the release notes
mention migrations that change data.

**Check:** the same checks as 2.4 and 2.5.

### 2.8 Back up and restore

Two things hold data: the database and the uploaded files. Back up both together, because rows
point at files.

```sh
mkdir -p backups
# Database (Postgres custom format)
docker compose -f docker-compose.prod.yml exec -T db pg_dump -U talen -Fc talen > backups/talen-$(date +%F).dump
# Uploaded files
docker run --rm -v talen-prod_media:/media:ro -v "$PWD/backups":/backup alpine \
  tar czf /backup/media-$(date +%F).tgz -C /media .
```

To restore, run these with the stack up. They replace the current data:

```sh
docker compose -f docker-compose.prod.yml exec -T db pg_restore -U talen -d talen --clean --if-exists --single-transaction < backups/talen-<date>.dump
docker run --rm -v talen-prod_media:/media -v "$PWD/backups":/backup alpine \
  sh -c "rm -rf /media/* && tar xzf /backup/media-<date>.tgz -C /media"
docker compose -f docker-compose.prod.yml restart app
```

Also keep `.env`: without its `DJANGO_SECRET_KEY`, everyone is logged out. The `caddy_data` volume
holds the certificates; losing it only means Caddy fetches new ones. Volumes are named
`talen-prod_<name>` (`docker volume ls | grep talen-prod`).

**Check:** after a backup, `docker compose -f docker-compose.prod.yml exec -T db pg_restore --list < backups/talen-<date>.dump | grep -c "TABLE DATA"`
prints a number above 20.

### 2.9 Behind another reverse proxy

If nginx, Traefik or a load balancer already terminates TLS on the server, let it keep ports 80
and 443 and run Caddy on plain HTTP behind it. Add to `.env`:

```sh
TALEN_SITE=:80                    # Caddy serves plain HTTP and gets no certificate
TALEN_HTTP_PORT=8080              # the host port your proxy forwards to
TALEN_HTTPS_PORT=8443             # any free port (unused)
TALEN_TRUSTED_PROXIES=private_ranges   # or your proxy's address, e.g. 172.17.0.1/32
```

Then restart the stack (`up -d --wait`). The outer proxy must:

- forward to `http://127.0.0.1:8080` and pass the `Host` header through unchanged (it must match
  `TALEN_DOMAIN`);
- send `X-Forwarded-Proto: https` and `X-Forwarded-For`. Without `TALEN_TRUSTED_PROXIES`, Caddy
  ignores them, Talen thinks requests are plain HTTP, and every login fails with 403 (CSRF);
- not buffer responses, and allow requests to stay open for at least 60 seconds. Live updates are
  server-sent events and the agent API long-polls. For nginx: `proxy_buffering off;` and
  `proxy_read_timeout 1h;`;
- accept request bodies at least as large as `DJANGO_MAX_UPLOAD_MB` (25 MB by default). For nginx:
  `client_max_body_size 30m;`.

If users reach the outer proxy over plain HTTP (only on a private network), also set
`DJANGO_SECURE_COOKIES=0`, or browsers won't send the login cookie back.

**Check:** `curl -s https://<domain>/health/` through the outer proxy prints `{"status": "ok"}`, and
logging in from a browser works.

### 2.10 Operating it

| Task | Command (from the checkout, prefix `docker compose -f docker-compose.prod.yml`) |
| --- | --- |
| Status | `ps` |
| Logs | `logs -f app` (or `db`, `caddy`) |
| Django shell | `exec app python manage.py shell` |
| Deployment checks | `exec app python manage.py check --deploy` |
| Stop / start | `down` / `up -d --wait` (`down -v` would delete all data: don't) |
| psql | `exec db psql -U talen` |

`check --deploy` warns about two things that are expected here. SSL redirect is done by Caddy.
HSTS is off until you set `DJANGO_HSTS_SECONDS` (for example `31536000`, once HTTPS has worked
for a while: browsers remember it, so a mistake is hard to undo).

**Never run more than one app container or uvicorn worker** (no `--scale app=2`, no `--workers`).
Live updates, event streams and `@here` go through an in-memory hub in one process. A second
process wouldn't see the first one's events (TODOs.md plans Postgres `LISTEN/NOTIFY` to lift
this). Scale up with a bigger server instead.

### Troubleshooting (production)

| Symptom | Cause | Fix |
| --- | --- | --- |
| `up` stops with "Set … in .env" | A required variable is empty | Step 2.3 |
| Caddy logs "challenge failed" or "no such host", and HTTPS doesn't work | DNS doesn't point at the server yet, or ports 80 and 443 are blocked | Fix the DNS record or firewall, then `restart caddy` |
| `400 Bad Request` for every page | The host name in the browser isn't `TALEN_DOMAIN` | Set `TALEN_DOMAIN` to the exact host name and `up -d --wait` |
| Login or every form fails with `403 Forbidden (CSRF)` | Behind another proxy whose `X-Forwarded-Proto` isn't trusted | Section 2.9, `TALEN_TRUSTED_PROXIES` |
| Login seems to work but you stay logged out | Secure cookies over plain HTTP | Use HTTPS, or `DJANGO_SECURE_COOKIES=0` (2.9) |
| The app container restarts in a loop, logs mention `password authentication failed` | `POSTGRES_PASSWORD` changed after the database was created | Put the original password back in `.env` |
| Messages from others only appear after a reload | A proxy in front buffers server-sent events | 2.9: turn buffering off |
| Drawing export returns `503 export_unavailable` | The exporter failed to run | `logs app` shows why; rebuild the image (`up -d --build --wait`) |
| The build is killed or `npm run build` fails with "out of memory" | Less than 2 GB of RAM | Add swap, or build elsewhere and push the image |

---

## Upgrading from the Tether name

Talen was called Tether before the rename. The rename changed the names that hold data (the
Postgres user and database, the Docker project and volume names) and the `TETHER_*` variables in
`.env`, so an install made before it needs moving once. A fresh install needs none of this.

What keeps working: agent tokens that start with `tether_` (new ones start with `talen_`), and
`DJANGO_*` settings. What resets: browser-side settings stored under `tether:` keys, such as the
saved Excalidraw library.

**Development.** The old database is the `tether` database in the `tether_pgdata` volume. If it only
holds demo data, skip the copying: start the new one and run `migrate` and `seed` (steps 1.4 to
1.7). To keep it, with the old container still running:

```sh
docker exec tether-db-1 pg_dump -U tether -Fc tether > tether-dev.dump
docker compose -f docker-compose.dev.yml up -d --wait
uv run manage.py migrate
docker compose -f docker-compose.dev.yml exec -T db pg_restore -U talen -d talen --clean --if-exists --no-owner < tether-dev.dump
docker rm -f tether-db-1 && docker volume rm tether_pgdata   # once you've checked the data
```

**Production.** The stack is now `talen-prod`, with new volumes, so the old data has to be copied
across.

1. Back up with the *old* names: the 2.8 commands with `-U tether tether` and the volume
   `tether-prod_media`.
2. Rename the variables in `.env`: `sed -i 's/^TETHER_/TALEN_/' .env`. The values stay the same.
3. Pull the new version and start it (2.7). It comes up with an empty database.
4. Restore the backup with the 2.8 commands (they use the new names), then check the site.
5. Remove the old stack and its volumes: `docker compose -p tether-prod down -v`.

---

## Reference

| File | Purpose |
| --- | --- |
| `docker-compose.dev.yml` | Development Postgres only (the app runs on the host) |
| `docker-compose.prod.yml` | Production: Postgres, app, Caddy |
| `Dockerfile` | The production image (Excalidraw build, Python venv and CSS, runtime with Node) |
| `deploy/entrypoint.sh` | The app container's start: migrate, collectstatic, uvicorn |
| `deploy/Caddyfile` | HTTPS, static files, the proxy to the app |
| `.env.example` | Production settings template |
| `docs/configuration.md` | Every environment variable the app reads |
| `docs/agent-api.md` | The agent API; agents themselves read `/agents.md` |
