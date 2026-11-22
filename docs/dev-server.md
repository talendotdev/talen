# Dev server

## How it runs

`uv run honcho -f Procfile.tailwind start` runs two processes:

| Process | Command | Role |
| --- | --- | --- |
| `django` | `uvicorn tether.asgi:application --reload …` | Serves the app over ASGI and restarts when files change |
| `tailwind` | `python manage.py tailwind start` | Standalone Tailwind CLI in watch mode. Rebuilds `theme/static/css/dist/styles.css` |

Postgres runs separately in Docker (see [configuration.md](configuration.md#database)). The T3 Code project has two scripts, and both start Postgres first with `docker compose -f docker-compose.dev.yml up -d --wait`. **Dev server** then runs the command above. **Setup** runs `uv sync`, `migrate`, `tailwind install`, and builds the Excalidraw bundle (`npm ci && npm run build` in `frontend/excalidraw`; see [frontend.md](frontend.md#drawings)). Setup also runs automatically when a new worktree is created.

## How browser reload works

django-browser-reload normally hooks into the `runserver` autoreloader to spot template and static changes. Uvicorn doesn't use that autoreloader, so those hooks never fire. Reloads rely on restarts instead:

1. Uvicorn watches `*.py`, `*.html` (`--reload-include '*.html'`) and the built CSS (`--reload-include 'theme/static/css/dist/*.css'`), and restarts when any of them changes.
2. Each process start generates a new random `version_id` in django-browser-reload.
3. The browser holds a long-lived event stream to `/__reload__/events/`. When the stream reconnects with a different `versionId`, the page reloads.

A template edit usually changes both the `.html` file and the compiled CSS. Uvicorn batches the two into one restart.

## Pitfalls

### The server hangs after a file change

**Symptom:** after an edit, every request (even `/health/`) hangs, and the old worker process stays alive.

**Cause:** on reload, uvicorn waits for open connections to finish before the old worker exits. The browser-reload event stream never finishes, so any open tab blocks the restart forever.

**Fix:** keep `--timeout-graceful-shutdown 1` in `Procfile.tailwind`. Uvicorn then cancels open connections after 1 second. `ERROR: Cancel 1 running task(s), timeout graceful shutdown exceeded` in the log is expected, not a failure.

### CSS, JS and toolbar assets return 404

**Symptom:** the page renders unstyled, htmx does nothing and the debug toolbar is unstyled.

**Cause:** uvicorn doesn't serve static files. `runserver` normally does that in development.

**Fix:** `tether/urls.py` adds `staticfiles_urlpatterns()`. That only serves files when `DEBUG` is on. See [configuration.md](configuration.md#deployment) for production.

### The Tailwind watcher exits immediately and takes the server with it

**Cause:** Tailwind v4's `--watch` exits when stdin closes. That happens under task runners, IDE terminals and honcho without a TTY. When one honcho process exits, honcho stops all the others.

**Fix:** `TAILWIND_STANDALONE_START_COMMAND_ARGS` in `tether/settings.py` passes `--watch=always`. Keep it if you change those arguments.

### Stopping the server leaves uvicorn and Tailwind running

**Cause:** `manage.py tailwind dev` runs honcho as a child process. If a SIGTERM reaches only the outer `manage.py` process, it exits and leaves honcho and its children running, still holding port 8000. Ctrl+C in a terminal is fine, because it signals the whole process group.

**Fix:** scripts and automation run `uv run honcho -f Procfile.tailwind start` directly. That shuts down cleanly on SIGTERM or SIGINT, whether the signal goes to the process or its group.

### Pages take forever to load with several tabs open

**Symptom:** a page load hangs, then completes the moment you close another Tether tab. The server is idle and `curl` answers at once.

**Cause:** browsers open at most 6 HTTP/1.1 connections per host and queue new requests behind them. Every open live-update stream holds one. Uvicorn has no HTTP/2, which would multiplex them.

**Fix:** only visible tabs and one hidden tab keep a stream (see [frontend.md](frontend.md#chat-ui-behaviour)). To check, count connections from the browser: `ss -tnp state established '( dport = :8000 )'`. `127.0.0.1:8000` and `localhost:8000` have separate budgets.

### Styles missing for templates in a new app

**Symptom:** a page in a newly created app (or any new top-level folder) renders with its Tailwind classes missing. Classes it shares with older templates still work, so the layout looks half-styled rather than unstyled.

**Cause:** Tailwind v4's watcher only watches the folders that existed when it started. It ignores new files *and edits* under a folder created later, and every rebuild it does writes CSS without those classes. A one-off `manage.py tailwind build` includes them, but the watcher's next rebuild drops them again.

**Fix:** restart the dev server (the **Dev server** script in T3) after `startapp` or after adding a top-level folder with templates. To check, grep the built CSS for a class that's only used in the new app: `grep -c 'flex-col-reverse' theme/static/css/dist/styles.css`.

## End-to-end checks

The repo doesn't include browser tests yet. For changes to htmx or live-update behaviour, drive two logged-in browsers against the dev server with Playwright: one acting, one watching for live updates. Fail on any console error.

- Playwright isn't a project dependency. Run it with `uv run --with playwright==1.64.1 python script.py`, from a script outside the repo, and pass `executable_path=` pointing at the cached `chrome-headless-shell` under `~/.cache/ms-playwright/` if its expected browser build isn't installed.
- The debug toolbar opens expanded on a fresh browser profile and covers the page at phone widths. Its handle also covers the message toolbar on the right edge. Hide `#djDebugRoot` with `style.display = 'none'` after each navigation. Don't remove it: the toolbar's own scripts throw if it's gone.
- Wait for `[data-live][data-connected]` (state `attached`) before acting, so the live connection is open.
- Tests write to the dev database. Delete what they create afterwards.

## Verifying changes

- Check that assets actually load, not just that tags render. Fetch the URLs from the page and expect 200:
  `curl -s -o /dev/null -w '%{http_code}\n' localhost:8000/static/css/dist/styles.css`
- Check a few class names that only appear in the templates you changed against the built CSS. A missing class won't produce any error.
- Use timeouts with curl (`-m 5`) so a stuck server fails fast instead of hanging your command.
- If you start your own server for a test, run it on another port (for example 8001) from a copy of the repo. Uvicorn watches the working directory, so test edits in the repo would also restart the user's server.
- When cleaning up processes with `pkill -f`, use a pattern that can't match your own shell command (for example `'bin/uvi[c]orn'`). Otherwise you kill your own shell.
