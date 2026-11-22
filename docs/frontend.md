# Frontend

Pages are server-rendered Django templates. Tailwind provides the styling, django-cotton provides components, and htmx handles interactivity.

## Templates

- `theme/templates/base.html` is the layout. It loads the compiled CSS (`{% tailwind_css %}`), htmx 2 (`{% htmx_script %}`) and django-htmx's helper script (`{% django_htmx_script %}`).
- The `<body>` sets `hx-headers` with the CSRF token, so htmx `POST`/`PUT`/`DELETE` requests pass CSRF checks without extra markup.
- Project templates live in `templates/` (`DIRS` in settings). App templates live in each app's `templates/` directory.
- Don't add template `loaders` or `APP_DIRS` to `TEMPLATES` by hand. django-cotton rewrites them when Django starts (see below).

## Tailwind CSS v4

- Uses django-tailwind's **standalone** template: the Tailwind CLI binary, with no Node.js or `package.json` (the only npm project is the Excalidraw bundle, below). It's pinned by `TAILWIND_STANDALONE_BINARY_VERSION` in settings and downloaded into `.venv` by `manage.py tailwind install`.
- The source is `theme/static_src/src/styles.css`. Its `@source "../../../**/*.{html,py,js}"` scans the whole repo. Files ignored by `.gitignore` (including `.venv`) are skipped, so third-party templates don't add classes.
- Tailwind generates only the classes it finds as literal strings in scanned files. Build class names in full: write `bg-red-500` and `bg-green-500`, not `bg-{{ color }}-500`.
- The output, `theme/static/css/dist/styles.css`, is gitignored. Run `manage.py tailwind build` in fresh checkouts and deploys. The dev watcher rebuilds it automatically.
- There's no daisyUI and no npm plugins. Adding an npm plugin means switching to the Node-based template.

## Themes and colours

- **Use the semantic colour utilities, not Tailwind's palette, for anything themed:** `bg-app`, `text-fg`, `text-fg-strong`, `text-muted`, `text-subtle`, `border-line`, `border-line-strong`, `bg-hover`, `bg-raised` (menus and popovers), `bg-input`, `bg-badge`, `bg-accent` (primary buttons), `text-link`, `text-danger`, `ring-focus`, plus `frame-*` (top bar and rail) and `sidebar-*`. They're CSS variables declared with `@theme inline` in `theme/static_src/src/styles.css`, so they change with the theme at runtime and still take opacity modifiers (`bg-link/15`). A hard-coded `bg-white` or `text-gray-900` looks right in one theme and broken in the others.
- **Themes** are listed in `tether/themes.py` (Aubergine dark is the default, Midnight and Aubergine light, plus "Sync with OS"), and each one's values are a `[data-theme="…"]` block in `styles.css`. To add a theme, add both. The choice is the `theme` cookie. The `tether.themes.theme` context processor renders it into `<html data-theme data-scheme data-theme-choice>`, so the first paint is right. "Sync with OS" can only be resolved in the browser, by the inline script in `base.html`'s `<head>` (inline so it runs before paint). Preferences (`accounts.views.preferences`) applies a choice in place through `tether.js`, with no request.
- `dark:` follows `data-scheme`, not the OS (`@custom-variant` in `styles.css`). Prefer tokens; use `dark:` only where light and dark need different structure, like the details modal's card backgrounds.
- Fixed colours are fine where they don't depend on the theme: avatar colours (`Member.avatar_color`, kept as full class names in Python so Tailwind sees them) and the agent marker green.
- **Rendered Markdown** can't carry utility classes, so `.message-body` in `styles.css` styles it (lists, code, quotes, tables). Use theme variables there too.
- The font is Lato, served from `theme/static/fonts/` (Latin subset). The CSS refers to it as `../../fonts/…`, relative to the built `css/dist/styles.css`.

## Cotton components

- Components live in `templates/cotton/`. `templates/cotton/button.html` is used as `<c-button>`, and subfolders map to dots (`cotton/forms/input.html` is `<c-forms.input>`).
- Declare props with `<c-vars …>`. Attributes that aren't declared there are rendered by `{{ attrs }}`.
- **Declare `class=""` in `<c-vars>` when the component merges its own classes with the caller's.** Otherwise `class` also ends up in `{{ attrs }}`, and the element gets two `class` attributes (see `button.html`).
- Pass objects (not strings) with a `:` prefix: `<c-field :field="form.username" />`, `<c-avatar :member="m" />`. A `:` attribute takes a variable or a Python literal, **not an expression or filter**: `:active="a == b"` and `:message="a|default:b"` both silently pass nothing useful. Use a template tag in a plain attribute instead (`active="{% if a == b %}true{% endif %}"`).
- Existing components:
  - `button`: `variant` is `primary` (green, as in Slack), `secondary`, `danger` or `ghost`. With `href` it renders an `<a>`.
  - `field`: label, widget, errors and help text for a bound form field (inputs and textareas).
  - `form_errors`: a form's non-field errors.
  - `checkbox`: a labelled checkbox for a `BooleanField`. `field` styles every input as a full-width text box, so it's wrong for checkboxes.
  - `filter_input`: a search box that filters a list as you type (see `data-filter` below).
  - `avatar`: a member's initials on a rounded square in their colour. Agents get a bot marker.
  - `agent_badge`: the "AGENT" tag, like Slack's "APP".
  - `centered_card`: a page with one centered card on the frame colour, plus an optional `footer` slot.
  - `rail_item`: a tab in the left rail (Home, DMs). The slot is the icon's SVG paths.
  - `compose_button`, `section_caret`: the sidebar's "New message" button and a collapsible section's caret.
  - `sidebar_item`: a link in the sidebar. `active` is a string (`active="{% if … %}true{% endif %}"`).
  - `message`: one message, with a hover toolbar (quick reactions, add reaction, reply, and a "More actions" menu for edit and delete) and an inline edit mode (`editing`). Needs `author` loaded, `continues` set by `chat.display.decorate`, plus `conversation` (with `workspace`) and `viewer`. The body goes through the `message_body` filter (Markdown, see backend.md).
  - `day_divider`: the "Today" / "Yesterday" / date separator. It isn't sticky: sticky siblings in one list all pile up at the top. Instead `[data-day-float]` in `chat/conversation.html` shows the label of the last divider scrolled past, and the next divider pushes it up (`updateDayFloat` in tether.js).
  - `composer` and `format_button`: the message input (see Chat UI behaviour).
  - `modal` and `modal_close`: a `<dialog>` that opens when swapped in (see below). `bare="true"` drops the title row for modals with their own header, which must then carry `id="modal-title"`.
  - `details_tab`: a tab in the channel details modal.
  - `theme_option`: a theme radio card in Preferences.
  - `reactions`: a message's reaction bar (pills that toggle your reaction, then an add-reaction pill). Always rendered, even empty (`empty:hidden`), so live updates have a target.
  - `channel_icon`: `#` for public channels, a lock for private ones. Use it wherever a channel name is shown. `size` sizes the lock; the `#` follows the font size.
  - `thread_summary`: "N replies" with recent repliers under a top-level message. It's always rendered, even empty, so live updates have a target.
  - `channel_intro` and `dm_intro`: the block at the start of a channel or DM, once there's no older history.
  - `menu_item` and `submenu`: items in right-click menus. `bell`: the notification bell (`muted`, and `label` when it means something on its own). `notify_options`: a channel's three notification choices.
  - `sidebar_section`: a collapsible Home sidebar section with its options menu and drop target. `rail_item` takes a `badge` slot.
  - `people_list`: a labelled list of members on a profile (Manager, Direct reports).
- `avatar` sizes are `xs` (sidebar DMs), `sm`, `md` and `lg`. Pass `ring` as the background it sits on (`ring-app`, `ring-sidebar`, `ring-frame`, `ring-raised`) so the agent marker's ring blends in. At `xs` and `sm` the marker is a plain dot. The avatar is `h-fit`, so a stretching flex row doesn't push the marker down.
- `tether.js` filters lists: `<input data-filter="#list">` hides `<li data-filter-text="…">` items that don't contain the typed text (`filter_input`, used by the member picker, switcher, channel browser and member lists).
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

- **Layout.** `chat/shell.html` follows Slack: a top bar with the search box, the left rail (workspace menu, Home, DMs, Create, your profile menu), and an inset card holding the sidebar, the main pane and `#thread-pane`. The body doesn't scroll, only the message list and the sidebar do. On narrow screens the rail and sidebar are off-canvas, toggled by the CSS-only `#nav-toggle` checkbox. The checkbox sits in a `group/nav` wrapper and the panels use `group-has-[#nav-toggle:checked]/nav:`, because the sidebar isn't a sibling of the checkbox, so `peer-` can't reach it.
- **Sidebar tabs.** The session's `sidebar_tab` (`chat.views.SIDEBAR_TAB_KEY`) picks the sidebar: `home` (collapsible Channels and Direct messages sections, which remember their state through `details[data-remember]`) or `dms` (every DM with its last message). The rail's DMs link (`chat:dms`) switches to `dms` and opens the latest DM. Home (`?tab=home` on the workspace URL) switches back. Opening a channel always switches to Home, since the DMs tab can't show it. The tab is per session, not per browser tab.
- **Search** in the top bar is a quick switcher (`chat:switcher`) over channels and people, not message search. Ctrl+K or ⌘K opens it. Enter opens the first match, and the arrow keys move through the list.
- **Scrolling.** The message scroller is `flex-col-reverse` around a single `#messages` element. That anchors scrolling to the bottom: the page opens at the newest message, appended messages stay in view, and older pages prepended above don't move what you're reading. In this layout `scrollTop` is 0 at the bottom and negative upwards, which is why the composer calls `scrollTo({top: 0})` to jump to the newest message.
- **History paging.** A sentinel at the top of the list (`hx-trigger="intersect once"`) loads the previous 50 messages and replaces itself with them, plus a new sentinel or the channel intro.
- **Grouping and dates** are decided server-side in `chat/display.py`, in the viewer's timezone. `theme/static/js/tether.js` stores the browser's timezone in a `tz` cookie, and `tether.middleware.timezone_middleware` activates it. Use the `date`/`time` filters (which convert to that timezone), not raw `.isoformat()`, for anything shown to people.
- **Modals.** Load a `<c-modal>` into `#modal-root` with `hx-get`. `tether.js` opens it with `showModal()`, closes it on backdrop click and Escape, and removes it from the DOM on close. Forms inside re-render themselves with `hx-target="this" hx-swap="outerHTML"`. On success, respond with `HttpResponseClientRedirect`.
- **Live updates.** `tether.js` (`live`) opens an `EventSource` to the `[data-live]` element's `data-live-url` (not htmx's SSE extension, so it can close and reopen the stream). `oob` events carry `hx-swap-oob` HTML, applied with `htmx.swap(…, {swapStyle: "none"})`; `notify` events carry JSON for a desktop notification. To update something live, give it a stable `id` and have the server send a replacement with `hx-swap-oob="true"` (or `beforeend:#target`, `delete`). `swapLive` drops out-of-band elements whose target isn't on the page before swapping. htmx would otherwise log `oobErrorNoTarget` for each one, and live updates routinely target things that aren't open (a closed thread pane, a message older than the loaded history). Normal htmx responses don't go through that filter, so only put out-of-band elements in them when the target is sure to exist.
- **Notification sound.** `chime` in tether.js synthesizes two sine notes with Web Audio, so there's no sound file. Browsers block audio until the person has clicked or typed on the page, so the AudioContext starts on the first `pointerdown` or `keydown`; a tab nobody has touched stays silent and leaves the sound to a tab that can play it. Each connected tab gets the same `notify` event, so a Web Lock per notification tag (`tether-chime-<tag>`) lets only one tab play it. Desktop notifications are `silent` while the chime is on, so the system's sound doesn't double it. "Play a sound" in Preferences is stored per browser.
- **Hidden tabs disconnect.** Browsers allow 6 HTTP/1.1 connections per host and queue page loads behind them, so a stream per tab made pages hang once a few tabs were open. Only visible tabs, plus one hidden tab per browser, keep a stream: the hidden one holds the `tether-background-live` Web Lock, and other hidden tabs close theirs and queue for the lock. When a tab reconnects (coming back into view, or after a dropped connection), `live.catchUp` fetches missed messages (`messages/?after=`) and `chat:live_refresh`, which re-sends the rail badges, sidebar, DMs tab and Activity list out of band. Edits and deletes made while disconnected show on reload. Don't add other long-lived connections per tab: django-browser-reload already shares one across tabs through a SharedWorker.
- **Message actions.** The toolbar shows on hover and on focus-within, and stays while its "More actions" menu is open (`group-has-[details[open]]:`). In development, the debug toolbar's handle on the right edge can cover it, so hide the debug toolbar if it gets in the way.
- **Inline edit.** Enter saves, Escape cancels (the textarea's `data-cancel` button refetches the message), and the caret starts at the end.
- **Thread pane.** `#thread-pane` in `chat/shell.html` is hidden while empty (`empty:hidden`), so keep the element free of whitespace when nothing is open. It's a full-screen overlay on narrow screens and a 26rem column from `md` up. `[data-close-thread="<url>"]` empties it and pushes the conversation URL. The copy of the parent at the top of the pane is rendered `readonly` (id `thread-parent-<id>`), so ids stay unique with the main list.
- **Menus** are `<details data-menu>`. `tether.js` closes them when you click outside or pick a link or button inside, for example one that opens a modal.
- **Composer.** A WYSIWYG `[data-editor]` contenteditable (`theme/static/js/editor.js`), used for new messages and the inline edit. It never submits HTML: every change serializes the content to Markdown into the form's hidden `body` input (`toMarkdown`), and the server renders that Markdown back. Keep the serializer and `chat/markdown.py` in step: whatever the renderer outputs must be editable and serialize back to the same Markdown (the edit box is loaded with the rendered HTML). Plain text is escaped so a literal `*` stays literal. Enter sends, Shift+Enter adds a line (a new item in a list), Enter in a code block adds a line and on an empty last line leaves it, and IME composition is respected. Paste is plain text. The send button turns green once there's text (`data-empty` on the form).
- **Typing Markdown converts in place** (`markdownShortcuts`): `**b**`, `*i*`/`_i_`, `~s~`, `` `code` `` when you type the closing mark (only after a space or at the start, so snake_case is safe), and `- `, `1. `, `> ` and ```` ``` ```` at the start of a line. Converted inline elements are followed by a zero-width space so typing continues unformatted; the serializer drops it.
- **Suggestions** (`#suggest`): `:` plus two letters suggests emoji from the picker's data, and a complete `:shortcode:` becomes the emoji. `@` suggests members from `chat:mention_candidates` (fetched once per page), plus `@channel` and `@here` when the editor has `data-mentions-all`. A mention is a `contenteditable=false` chip that serializes to `<@id>`.
- **Formatting** goes through `execCommand` (bold, italic, lists, links, quote), so the browser's undo works; code and code blocks are inserted as HTML. Toolbar buttons show whether the selection has their format (`aria-pressed`). The shortcuts are Slack's (`SHORTCUTS` in `editor.js`); Ctrl+U is swallowed, since Markdown has no underline. The formatting bar's state is `data-format-bar` on the form: `off`, `on` (pinned with "Aa", remembered in localStorage) or `float` (shown above the box while text is selected). Toolbar buttons cancel `mousedown`, so clicking them keeps the editor's focus and selection.
- **Hover cards.** `[data-profile-card="<card url>"]` on names, avatars and mentions shows `#profile-card` after a short hover, or at once on click. Cards are cached per page. The full profile opens in `#thread-pane`; `[data-close-pane]` empties it.
- **Right-click menus.** `[data-context-menu="<url>"]` on messages, names and avatars, and sidebar channels and DMs. tether.js fetches the menu (server-rendered, so it follows permissions: `chat/menus.html`, `workspaces/profile.html#menu`) and shows it at the pointer in `#context-menu`. The innermost element wins, so a name inside a message gets the person's menu. The browser's own menu still shows in the editor, inputs, and over selected text. Menu items are `<c-menu-item>`, submenus `<c-submenu>`; `[data-copy]` copies its value and shows a toast. The popover must stay `overflow-visible`, or submenus are clipped.
- **Activity tab.** The session's `sidebar_tab` can also be `activity`, which lists `#activity-list` in the sidebar and stays while you open conversations. The filter chips hide kinds client-side, and "Only show unread" hides read items (localStorage). Read items are always in the list otherwise: reading only clears the dot and the badge.
- **Sidebar sections** collapse and remember it like the defaults. Drag a `[draggable][data-move-url]` item onto a `[data-section-drop]` section, or use Move to in its right-click menu. A modal that finishes its job can answer with `HX-Trigger: tether:close-modal`.
- **Menus near the bottom** of the message list open upwards (a `toggle` listener in tether.js flips `details[data-menu]` panels that would be cut off).
- **Emoji picker.** One `#emoji-picker` popover per page (`popover` attribute: light dismiss and Escape for free), built by `tether.js` the first time it opens, from `chat/static/chat/emoji.json`. Any `[data-emoji-picker]` button opens it next to itself. `"react"` buttons carry `data-react-url` and `data-react-target`, and picking posts the reaction with `htmx.ajax` (with the button as `source`, so the body's `hx-headers` with CSRF and the client id apply). `"insert"` buttons insert into their form's textarea. Search ranks exact shortcodes first (`fire` is 🔥, not ❤️‍🔥). "Frequently used" counts picks in localStorage.

## Canvases

- A canvas page (`chat/canvas.html`) is the WYSIWYG editor in `data-mode="document"`: Enter makes a new paragraph rather than sending, `# `/`## `/`### ` make headings, `[] ` makes a checklist, and the toolbar has headings and checklists. Text typed into an empty canvas is wrapped in a `<p>` first (`ensureBlock`), since headings and lists need a block to apply to.
- Checklists are `- [ ]` / `- [x]` in Markdown and render with disabled checkboxes (mdit-py-plugins' tasklists). In the editor they're `ul[data-checklist] > li[data-checked]` with the box drawn in CSS, so a click left of the item toggles it. `adoptChecklists` converts rendered ones when the editor loads.
- `theme/static/js/documents.js` autosaves: every `tether:change` from the editor (fired by `sync`, not for loading content) debounces a save of the Markdown with the version it started from. A 409 means someone else saved first; the banner offers their version or yours (`force`). A `doc` live event from someone else's save fetches the new content and replaces it if nothing is unsaved here, or raises the banner. It's whole-document last-writer-asks, not character-level co-editing.
- Mention chips are inserted with DOM ranges (`insertNode`), not `execCommand("insertHTML")`: Chrome moves a `contenteditable=false` element out of the paragraph it was inserted into.

## Drawings

- Excalidraw is a React component published only as ES modules. Rather than load it from a CDN at runtime, `frontend/excalidraw/` (the repo's only npm project, with exact versions) bundles it with React using esbuild into `theme/static/vendor/excalidraw/`: `excalidraw.js` and its lazy chunks (about 9 MB, fetched as needed), `excalidraw.css`, and the fonts (13 MB, fetched as needed). The output is gitignored, like the Tailwind CSS; Setup builds it. To upgrade, change the versions in `package.json`, run `npm install` there, rebuild, and check a drawing page.
- `entry.js` exports `mount(element, props)` (props are Excalidraw's own) plus `reconcileElements`, `restoreElements`, `exportToSvg` and `CaptureUpdateAction`. `window.EXCALIDRAW_ASSET_PATH` (set in `chat/drawing.html`) points Excalidraw at the vendored fonts. The image tool is off: there's no file storage yet.
- `theme/static/js/drawing.js` (a module) imports the bundle, follows Tether's theme, and saves only elements whose `version` is newer than what the server has, with an SVG preview at most every 5 seconds. Someone else's save arrives as a `doc` event; the page fetches the scene and merges it with Excalidraw's `reconcileElements`, so two people drawing at once both keep their work.
- Excalidraw registers an `unload` listener, so Chrome logs "Permissions policy violation: unload is not allowed" in some contexts. It's harmless and comes from the library.
- In Playwright, click a tool's `label:has([data-testid=toolbar-rectangle])` (the radio input is covered by its icon), and draw away from the left edge: the style panel covers it while a shape is selected.

## Debug toolbar and htmx

- The toolbar is only added to full HTML responses, because it inserts itself before `</body>`. htmx partials don't have `</body>`, so they're left alone.
- `ROOT_TAG_EXTRA_ATTRS = 'hx-preserve'` keeps the toolbar in place if pages start using `hx-boost`.
- The Profiling panel turns itself off for async requests. Other panels work under ASGI.
