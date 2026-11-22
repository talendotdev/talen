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
- Pass objects (not strings) with a `:` prefix: `<c-field :field="form.username" />`, `<c-avatar :member="m" />`. A `:` attribute takes a variable or a Python literal, **not an expression or filter**: `:active="a == b"` and `:message="a|default:b"` both silently pass nothing useful. Use a template tag in a plain attribute instead (`active="{% if a == b %}true{% endif %}"`).
- Existing components:
  - `button`: `variant` is `primary`, `secondary` or `ghost`. With `href` it renders an `<a>`.
  - `field`: label, widget, errors and help text for a bound form field.
  - `form_errors`: a form's non-field errors.
  - `avatar`: a member's initials. Agents get a square shape and a bot marker. `size` is `sm`, `md` or `lg`.
  - `agent_badge`: the "Agent" pill.
  - `centered_card`: a page with one centered card, plus an optional `footer` slot.
  - `sidebar_item`: a link in the dark sidebar. `active` is a string (`active="{% if … %}true{% endif %}"`).
  - `message`: one message, with a hover toolbar (edit and delete on your own messages) and an inline edit mode (`editing`). Needs `author` loaded, `continues` set by `chat.display.decorate`, plus `conversation` (with `workspace`) and `viewer`.
  - `day_divider`: the sticky "Today" / "Yesterday" / date separator.
  - `composer`: the message input. Posts over htmx and appends the response to `target`.
  - `modal`: a `<dialog>` that opens when swapped in (see below).
  - `reactions`: a message's reaction bar (pills that toggle your reaction). Always rendered, even empty (`empty:hidden`), so live updates have a target. The "Add reaction" picker lives in the `message` toolbar and gets its emoji from `{% reaction_emoji as choices %}` (`{% load chat %}`).
  - `channel_icon`: `#` for public channels, a lock for private ones. Use it wherever a channel name is shown.
  - `checkbox`: a labelled checkbox for a `BooleanField`. `field` styles every input as a full-width text box, so it's wrong for checkboxes.
  - `thread_summary`: "N replies" with recent repliers under a top-level message. It's always rendered, even empty, so live updates have a target.
  - `channel_intro` and `dm_intro`: the block at the start of a channel or DM, once there's no older history.
- `avatar` sizes are `xs` (sidebar DMs), `sm`, `md` and `lg`. On a dark background, pass `ring="ring-gray-950"` so the agent marker's ring blends in. At `xs` the marker is a plain dot.
- `tether.js` filters lists: `<input data-filter="#list">` hides `<li data-filter-text="…">` items that don't contain the typed text (used by the member picker).
  Agents must always be visually distinct from humans: use `avatar` and `agent_badge` rather than hand-rolling member UI.
- `field` styles Django's own widget HTML with descendant selectors (`[&_input]:…`) on its wrapper, so widget attrs (`autofocus`, `autocomplete`, `required`) are kept. Don't restyle inputs by setting `class` in form classes.
- htmx attributes passed to a component (`hx-get`, `hx-target`, …) go through `{{ attrs }}`, so components work with htmx without extra props.
- The `django_cotton` app sets itself up automatically. It wraps the loaders in the cached loader with `django_cotton.cotton_loader.Loader` first, and adds `cotton` as a template builtin. The cached loader normally clears itself through the `runserver` autoreloader, which doesn't run under uvicorn. Edited templates take effect only because uvicorn restarts on `.html` changes (see [dev-server.md](dev-server.md#how-browser-reload-works)). If you run uvicorn without `--reload-include '*.html'`, template edits won't show until the next restart.

## htmx

- htmx **2** is served from django-htmx's bundled copy. htmx 4 is also bundled: switch with `{% htmx_script version=4 %}` in `base.html`.
- `HtmxMiddleware` adds `request.htmx` (falsy for normal requests). Type-annotate views with `HtmxHttpRequest`, or `WorkspaceRequest` for workspace views, from `tether/http.py`.
- **Fragments are template partials** (built into Django 6): wrap the fragment in `{% partialdef name inline %}…{% endpartialdef %}` in the page that shows it, and render it alone with `render(request, "app/page.html#name", …)`. Partials can nest (`chat/conversation.html` has `history` containing `message_list`) and can sit inside Cotton slots (`chat/channel_new.html`). A partial gets only the context you pass, so pass everything it uses.
- If one URL serves both full pages and htmx requests, branch on `request.htmx`.
- Use `django_htmx.http` helpers (`HttpResponseClientRedirect`, `trigger_client_event`, `retarget`, …) instead of setting `HX-*` response headers by hand.

## Chat UI behaviour

- **Layout.** `chat/shell.html` is a full-height flex layout: sidebar, main pane, and an empty `#thread-pane` for section 4. The body doesn't scroll, only the message list and the sidebar do. On narrow screens the sidebar is off-canvas, toggled by the CSS-only `#nav-toggle` checkbox (`peer-checked:`), so it needs no JavaScript.
- **Scrolling.** The message scroller is `flex-col-reverse` around a single `#messages` element. That anchors scrolling to the bottom: the page opens at the newest message, appended messages stay in view, and older pages prepended above don't move what you're reading. In this layout `scrollTop` is 0 at the bottom and negative upwards, which is why the composer calls `scrollTo({top: 0})` to jump to the newest message.
- **History paging.** A sentinel at the top of the list (`hx-trigger="intersect once"`) loads the previous 50 messages and replaces itself with them, plus a new sentinel or the channel intro.
- **Grouping and dates** are decided server-side in `chat/display.py`, in the viewer's timezone. `theme/static/js/tether.js` stores the browser's timezone in a `tz` cookie, and `tether.middleware.timezone_middleware` activates it. Use the `date`/`time` filters (which convert to that timezone), not raw `.isoformat()`, for anything shown to people.
- **Modals.** Load a `<c-modal>` into `#modal-root` with `hx-get`. `tether.js` opens it with `showModal()`, closes it on backdrop click and Escape, and removes it from the DOM on close. Forms inside re-render themselves with `hx-target="this" hx-swap="outerHTML"`. On success, respond with `HttpResponseClientRedirect`.
- **Live updates.** `chat/shell.html` opens one SSE connection per page (`hx-ext="sse"`, extension loaded through `{% htmx_script extensions="hx-sse" %}`). Its only listener is `<div sse-swap="oob" hx-swap="none">`: events carry `hx-swap-oob` HTML, which htmx applies even with `hx-swap="none"`. To update something live, give it a stable `id` and have the server send a replacement with `hx-swap-oob="true"` (or `beforeend:#target`, `delete`). `tether.js` intercepts `htmx:sseBeforeMessage` and drops out-of-band elements whose target isn't on the page before calling `htmx.swap`. htmx would otherwise log `oobErrorNoTarget` for each one, and live updates routinely target things that aren't open (a closed thread pane, a message older than the loaded history). Normal htmx responses don't go through that filter, so only put out-of-band elements in them when the target is sure to exist.
- **Message actions.** The toolbar shows on hover and on focus-within. In development, the debug toolbar's handle on the right edge can cover it, so hide the debug toolbar if it gets in the way.
- **Inline edit.** Enter saves, Escape cancels (the textarea's `data-cancel` button refetches the message), and the caret starts at the end.
- **Thread pane.** `#thread-pane` in `chat/shell.html` is hidden while empty (`empty:hidden`), so keep the element free of whitespace when nothing is open. It's a full-screen overlay on narrow screens and a 26rem column from `md` up. `[data-close-thread="<url>"]` empties it and pushes the conversation URL. The copy of the parent at the top of the pane is rendered `readonly` (id `thread-parent-<id>`), so ids stay unique with the main list.
- **Menus** are `<details data-menu>`. `tether.js` closes them when you click outside or pick a link or button inside, for example one that opens a modal.
- **Composer.** Enter submits, Shift+Enter adds a newline, and IME composition is respected. The handler lives in `tether.js` and applies to any `textarea[data-composer]`. The textarea grows with its content through `field-sizing: content`.

## Debug toolbar and htmx

- The toolbar is only added to full HTML responses, because it inserts itself before `</body>`. htmx partials don't have `</body>`, so they're left alone.
- `ROOT_TAG_EXTRA_ATTRS = 'hx-preserve'` keeps the toolbar in place if pages start using `hx-boost`.
- The Profiling panel turns itself off for async requests. Other panels work under ASGI.
