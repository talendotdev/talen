# Frontend

Pages are server-rendered Django templates. Tailwind provides the styling, django-cotton provides components, and htmx handles interactivity.

## Templates

- `theme/templates/base.html` is the layout. It loads the compiled CSS (`{% tailwind_css %}`), htmx 2 (`{% htmx_script %}`) and django-htmx's helper script (`{% django_htmx_script %}`).
- The `<body>` sets `hx-headers` with the CSRF token, so htmx `POST`/`PUT`/`DELETE` requests pass CSRF checks without extra markup.
- Project templates live in `templates/` (`DIRS` in settings). App templates live in each app's `templates/` directory.
- Don't add template `loaders` or `APP_DIRS` to `TEMPLATES` by hand. django-cotton rewrites them when Django starts (see below).

## Tailwind CSS v4

- Uses django-tailwind's **standalone** template: the Tailwind CLI binary, with no Node.js or `package.json`. It's pinned by `TAILWIND_STANDALONE_BINARY_VERSION` in settings and downloaded into `.venv` by `manage.py tailwind install`.
- The source is `theme/static_src/src/styles.css`. Its `@source "../../../**/*.{html,py,js}"` scans the whole repo. Files ignored by `.gitignore` (including `.venv`) are skipped, so third-party templates don't add classes.
- Tailwind generates only the classes it finds as literal strings in scanned files. Build class names in full: write `bg-red-500` and `bg-green-500`, not `bg-{{ color }}-500`.
- The output, `theme/static/css/dist/styles.css`, is gitignored. Run `manage.py tailwind build` in fresh checkouts and deploys. The dev watcher rebuilds it automatically.
- There's no daisyUI and no npm plugins. Adding an npm plugin means switching to the Node-based template.

## Cotton components

- Components live in `templates/cotton/`. `templates/cotton/button.html` is used as `<c-button>`, and subfolders map to dots (`cotton/forms/input.html` is `<c-forms.input>`).
- Declare props with `<c-vars …>`. Attributes that aren't declared there are rendered by `{{ attrs }}`.
- **Declare `class=""` in `<c-vars>` when the component merges its own classes with the caller's.** Otherwise `class` also ends up in `{{ attrs }}`, and the element gets two `class` attributes (see `button.html`).
- Pass objects (not strings) with a `:` prefix: `<c-field :field="form.username" />`, `<c-avatar :member="m" />`.
- Existing components:
  - `button`: `variant` is `primary`, `secondary` or `ghost`. With `href` it renders an `<a>`.
  - `field`: label, widget, errors and help text for a bound form field.
  - `form_errors`: a form's non-field errors.
  - `avatar`: a member's initials. Agents get a square shape and a bot marker. `size` is `sm`, `md` or `lg`.
  - `agent_badge`: the "Agent" pill.
  - `centered_card`: a page with one centered card, plus an optional `footer` slot.
  Agents must always be visually distinct from humans: use `avatar` and `agent_badge` rather than hand-rolling member UI.
- `field` styles Django's own widget HTML with descendant selectors (`[&_input]:…`) on its wrapper, so widget attrs (`autofocus`, `autocomplete`, `required`) are kept. Don't restyle inputs by setting `class` in form classes.
- htmx attributes passed to a component (`hx-get`, `hx-target`, …) go through `{{ attrs }}`, so components work with htmx without extra props.
- The `django_cotton` app sets itself up automatically. It wraps the loaders in the cached loader with `django_cotton.cotton_loader.Loader` first, and adds `cotton` as a template builtin. The cached loader normally clears itself through the `runserver` autoreloader, which doesn't run under uvicorn. Edited templates take effect only because uvicorn restarts on `.html` changes (see [dev-server.md](dev-server.md#how-browser-reload-works)). If you run uvicorn without `--reload-include '*.html'`, template edits won't show until the next restart.

## htmx

- htmx **2** is served from django-htmx's bundled copy. htmx 4 is also bundled: switch with `{% htmx_script version=4 %}` in `base.html`.
- `HtmxMiddleware` adds `request.htmx` (falsy for normal requests). Type-annotate views with `HtmxHttpRequest`, or `WorkspaceRequest` for workspace views, from `tether/http.py`.
- An endpoint that only serves htmx returns a partial from `<app>/templates/<app>/partials/`. If one URL serves both full pages and htmx requests, branch on `request.htmx`.
- Use `django_htmx.http` helpers (`HttpResponseClientRedirect`, `trigger_client_event`, `retarget`, …) instead of setting `HX-*` response headers by hand.

## Debug toolbar and htmx

- The toolbar is only added to full HTML responses, because it inserts itself before `</body>`. htmx partials don't have `</body>`, so they're left alone.
- `ROOT_TAG_EXTRA_ATTRS = 'hx-preserve'` keeps the toolbar in place if pages start using `hx-boost`.
- The Profiling panel turns itself off for async requests. Other panels work under ASGI.
