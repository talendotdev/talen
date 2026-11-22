// Small behaviours that htmx doesn't cover. Loaded on every page (theme/templates/base.html).

const isMac = /Mac|iPhone|iPad/.test(navigator.platform);
const modKey = (event) => (isMac ? event.metaKey : event.ctrlKey);

const store = {
  get(key, fallback = null) {
    try {
      const value = localStorage.getItem(`tether:${key}`);
      return value === null ? fallback : JSON.parse(value);
    } catch {
      return fallback;
    }
  },
  set(key, value) {
    try {
      localStorage.setItem(`tether:${key}`, JSON.stringify(value));
    } catch {
      // Private mode or storage disabled: preferences just don't persist.
    }
  },
};

// Tell the server the browser's timezone so it renders local times (tether/middleware.py).
(() => {
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (tz && !document.cookie.split("; ").includes(`tz=${tz}`)) {
    document.cookie = `tz=${tz}; path=/; max-age=31536000; samesite=lax`;
  }
})();

// Themes ---------------------------------------------------------------------------------------
// The server renders <html data-theme> from the `theme` cookie (tether/themes.py). Choosing one
// in Preferences sets the cookie and applies it at once. "system" follows the OS (see base.html).

const darkQuery = matchMedia("(prefers-color-scheme: dark)");

function applyTheme(choice, scheme) {
  const root = document.documentElement;
  root.dataset.themeChoice = choice;
  if (choice === "system") {
    root.dataset.theme = root.dataset.scheme = darkQuery.matches ? "dark" : "light";
  } else {
    root.dataset.theme = choice;
    root.dataset.scheme = scheme;
  }
}

darkQuery.addEventListener("change", () => {
  if (document.documentElement.dataset.themeChoice === "system") applyTheme("system");
});

document.addEventListener("change", (event) => {
  const input = event.target.closest?.("input[data-theme-option]");
  if (!input) return;
  document.cookie = `theme=${input.value}; path=/; max-age=31536000; samesite=lax`;
  applyTheme(input.value, input.dataset.scheme);
});

// Modals ---------------------------------------------------------------------------------------
// A <dialog data-modal> swapped in by htmx opens itself and is removed when closed.

htmx.onLoad((root) => {
  const dialogs = [root, ...(root.querySelectorAll?.("dialog[data-modal]") ?? [])];
  for (const dialog of dialogs) {
    if (!(dialog instanceof HTMLDialogElement) || !dialog.hasAttribute("data-modal")) continue;
    dialog.addEventListener("close", () => dialog.remove());
    // A click on the backdrop lands on the <dialog> itself, not its content.
    dialog.addEventListener("click", (e) => e.target === dialog && dialog.close());
    if (!dialog.open) dialog.showModal();
  }
});

// Composer -------------------------------------------------------------------------------------
// Any textarea[data-composer]: Enter sends, Shift+Enter inserts a newline (and continues a
// list), formatting shortcuts. Bodies are Markdown (chat/markdown.py).

const FORMATS = {
  bold: { wrap: "**" },
  italic: { wrap: "_" },
  strike: { wrap: "~~" },
  code: { wrap: "`" },
  codeblock: { block: "```" },
  link: { link: true },
  quote: { line: () => "> ", match: /^> ?/ },
  bullet: { line: () => "- ", match: /^[-*] / },
  ordered: { line: (i) => `${i + 1}. `, match: /^\d+\. / },
};

// Slack's shortcuts. `code` is the physical key, so Shift doesn't change it.
const SHORTCUTS = [
  { code: "KeyB", format: "bold" },
  { code: "KeyI", format: "italic" },
  { code: "KeyX", shift: true, format: "strike" },
  { code: "KeyC", shift: true, format: "code" },
  { code: "KeyC", shift: true, alt: true, format: "codeblock" },
  { code: "KeyU", shift: true, format: "link" },
  { code: "Digit7", shift: true, format: "ordered" },
  { code: "Digit8", shift: true, format: "bullet" },
  { code: "Digit9", shift: true, format: "quote" },
];

// Replace a range, keeping the browser's undo history where it can.
function replaceRange(textarea, start, end, text) {
  textarea.focus();
  textarea.setSelectionRange(start, end);
  // insertText with "" doesn't reliably delete just the selection; "delete" does.
  const done = text ? document.execCommand("insertText", false, text) : start === end || document.execCommand("delete");
  if (!done) {
    textarea.setRangeText(text, start, end, "end");
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  }
}

function applyFormat(textarea, name) {
  const format = FORMATS[name];
  const { value, selectionStart: start, selectionEnd: end } = textarea;
  const selected = value.slice(start, end);

  if (format.wrap) {
    const mark = format.wrap;
    if (value.slice(start - mark.length, start) === mark && value.slice(end, end + mark.length) === mark) {
      replaceRange(textarea, start - mark.length, end + mark.length, selected);
      textarea.setSelectionRange(start - mark.length, end - mark.length);
    } else {
      replaceRange(textarea, start, end, mark + selected + mark);
      textarea.setSelectionRange(start + mark.length, end + mark.length);
    }
  } else if (format.block) {
    const before = start > 0 && value[start - 1] !== "\n" ? "\n" : "";
    replaceRange(textarea, start, end, `${before}${format.block}\n${selected}\n${format.block}`);
    const inner = start + before.length + format.block.length + 1;
    textarea.setSelectionRange(inner, inner + selected.length);
  } else if (format.link) {
    const isUrl = /^https?:\/\/\S+$/.test(selected);
    const text = isUrl ? "" : selected;
    replaceRange(textarea, start, end, `[${text}](${isUrl ? selected : "url"})`);
    if (isUrl) textarea.setSelectionRange(start + 1, start + 1);
    else textarea.setSelectionRange(start + text.length + 3, start + text.length + 6);
  } else {
    // A line format: applies to every line the selection touches, or removes itself.
    const lineStart = value.lastIndexOf("\n", start - 1) + 1;
    let lineEnd = value.indexOf("\n", end);
    if (lineEnd === -1) lineEnd = value.length;
    const lines = value.slice(lineStart, lineEnd).split("\n");
    const remove = lines.every((line) => format.match.test(line));
    const result = lines.map((line, i) => (remove ? line.replace(format.match, "") : format.line(i) + line)).join("\n");
    replaceRange(textarea, lineStart, lineEnd, result);
    if (start === end) {
      textarea.setSelectionRange(lineStart + result.length, lineStart + result.length);
    } else {
      textarea.setSelectionRange(lineStart, lineStart + result.length);
    }
  }
  syncFormatBar(textarea.closest("form[data-composer-form]"));
}

// Is the caret inside a ``` code block that hasn't been closed yet?
const inOpenCodeBlock = (textarea) => (textarea.value.slice(0, textarea.selectionStart).match(/```/g)?.length ?? 0) % 2 === 1;

document.addEventListener("keydown", (event) => {
  const textarea = event.target.closest?.("textarea[data-composer]");
  if (!textarea || event.isComposing) return;

  if (modKey(event)) {
    const shortcut = SHORTCUTS.find(
      (s) => s.code === event.code && !!s.shift === event.shiftKey && !!s.alt === event.altKey,
    );
    if (shortcut) {
      event.preventDefault();
      applyFormat(textarea, shortcut.format);
    }
    return;
  }
  if (event.key !== "Enter") return;

  if (event.shiftKey) {
    // Continue a list on the next line; an empty item ends the list.
    const { value, selectionStart: caret } = textarea;
    const lineStart = value.lastIndexOf("\n", caret - 1) + 1;
    const match = value.slice(lineStart, caret).match(/^(\s*)([-*]|(\d+)\.) (.*)$/);
    if (!match) return;
    event.preventDefault();
    if (!match[4]) {
      replaceRange(textarea, lineStart, caret, "");
    } else {
      const marker = match[3] ? `${Number(match[3]) + 1}.` : match[2];
      replaceRange(textarea, caret, caret, `\n${match[1]}${marker} `);
    }
    return;
  }
  if (inOpenCodeBlock(textarea)) return; // Enter adds lines to the code until it's closed.
  event.preventDefault();
  if (textarea.value.trim()) textarea.form.requestSubmit();
});

// The formatting bar: pinned open with "Aa" (remembered), or floating above the composer while
// text is selected. Its state is data-format-bar on the form: on, off or float.
function syncFormatBar(form) {
  if (!form) return;
  const pinned = store.get("format-bar", false);
  const textarea = form.querySelector("textarea[data-composer]");
  const selecting = document.activeElement === textarea && textarea.selectionStart !== textarea.selectionEnd;
  form.dataset.formatBar = pinned ? "on" : selecting ? "float" : "off";
  const toggle = form.querySelector("[data-toggle-format]");
  toggle?.setAttribute("aria-pressed", String(pinned));
  toggle?.setAttribute("aria-label", pinned ? "Hide formatting" : "Show formatting");
  if (toggle) toggle.title = toggle.getAttribute("aria-label");
}

htmx.onLoad((root) => {
  for (const form of root.querySelectorAll?.("form[data-composer-form]") ?? []) syncFormatBar(form);
});

for (const type of ["select", "keyup", "mouseup", "focusout"]) {
  document.addEventListener(type, (event) => {
    const textarea = event.target.closest?.("textarea[data-composer]");
    if (textarea) setTimeout(() => syncFormatBar(textarea.closest("form[data-composer-form]")));
  });
}

document.addEventListener("mousedown", (event) => {
  // Keep the textarea's focus and selection when clicking the formatting bar.
  if (event.target.closest?.("[data-format], [data-toggle-format]")) event.preventDefault();
});

document.addEventListener("click", (event) => {
  const button = event.target.closest?.("[data-format]");
  if (button) {
    applyFormat(button.closest("form").querySelector("textarea[data-composer]"), button.dataset.format);
    return;
  }
  const toggle = event.target.closest?.("[data-toggle-format]");
  if (toggle) {
    store.set("format-bar", !store.get("format-bar", false));
    for (const form of document.querySelectorAll("form[data-composer-form]")) syncFormatBar(form);
    toggle.closest("form").querySelector("textarea[data-composer]").focus();
  }
});

// Inline message edit: focus the textarea with the caret at the end; Escape cancels.
htmx.onLoad((root) => {
  const textarea = root.querySelector?.("textarea[data-edit]");
  if (!textarea) return;
  textarea.focus();
  textarea.setSelectionRange(textarea.value.length, textarea.value.length);
});
document.addEventListener("keydown", (event) => {
  const textarea = event.target.closest?.("textarea[data-edit]");
  if (!textarea || event.key !== "Escape") return;
  event.preventDefault();
  textarea.form.querySelector("[data-cancel]")?.click();
});

// Emoji picker ---------------------------------------------------------------------------------
// One popover per page (#emoji-picker in chat/shell.html), built the first time it opens from
// chat/static/chat/emoji.json. Buttons opt in with data-emoji-picker:
//   "react":  data-react-url and data-react-target; picking toggles that reaction.
//   "insert": inserts the emoji into the composer the button sits in.

const DEFAULT_FREQUENT = ["👍", "❤️", "😂", "🎉", "👀", "🙏", "✅", "🚀", "🙌", "🔥", "💯", "👏"];
const FREQUENT_SHOWN = 18;

const emojiPicker = {
  el: null,
  data: null,
  anchor: null,
  closedAt: 0,
  closedAnchor: null,

  async open(anchor) {
    this.el ??= document.getElementById("emoji-picker");
    if (!this.el) return;
    if (this.closedAnchor === anchor && performance.now() - this.closedAt < 300) return; // A second click closes.
    this.anchor = anchor;
    if (!this.data) {
      this.data = await (await fetch(this.el.dataset.src)).json();
      this.build();
    }
    this.renderFrequent();
    this.search("");
    this.el.showPopover();
    this.position();
    this.el.querySelector("[data-emoji-scroll]").scrollTop = 0;
    this.el.querySelector("[data-emoji-search]").focus();
  },

  build() {
    const esc = (text) => text.replace(/[&"<>]/g, (c) => `&#${c.charCodeAt(0)};`);
    const button = ([emoji, name, codes]) =>
      `<button type="button" data-emoji="${emoji}" data-name="${esc(codes.split(" ")[0] || name)}" title=":${esc(codes.split(" ")[0] || name)}:" class="inline-flex size-9 items-center justify-center rounded-md text-[22px] leading-none hover:bg-hover focus:bg-hover focus:outline-none">${emoji}</button>`;
    const section = (id, title, body) =>
      `<section data-group="${id}"><h3 class="sticky top-0 z-10 bg-raised px-1 py-1.5 text-[13px] font-bold text-muted">${title}</h3><div class="grid grid-cols-9">${body}</div></section>`;
    const groups = this.data.groups;
    this.el.innerHTML = `
      <div class="flex h-full flex-col">
        <div class="p-3 pb-2">
          <input type="search" data-emoji-search placeholder="Search all emoji" aria-label="Search emoji" autocomplete="off"
            class="block h-9 w-full rounded-lg border border-line-strong bg-input px-3 text-[15px] text-fg-strong placeholder:text-subtle focus:border-focus focus:outline-none">
        </div>
        <div class="flex justify-between border-b border-line px-2" data-emoji-tabs>
          <button type="button" data-emoji-tab="frequent" title="Frequently used" class="inline-flex size-8 items-center justify-center rounded-md text-lg opacity-70 hover:bg-hover hover:opacity-100">🕘</button>
          ${groups.map((g, i) => `<button type="button" data-emoji-tab="${i}" title="${g.name}" class="inline-flex size-8 items-center justify-center rounded-md text-lg opacity-70 hover:bg-hover hover:opacity-100">${g.icon}</button>`).join("")}
        </div>
        <div class="relative min-h-0 flex-1 overflow-y-auto px-2 pb-2" data-emoji-scroll>
          <section data-emoji-results hidden><h3 class="px-1 py-1.5 text-[13px] font-bold text-muted">Search results</h3><div class="grid grid-cols-9" data-emoji-result-grid></div><p data-emoji-none hidden class="px-1 py-6 text-center text-[15px] text-muted">No emoji match that.</p></section>
          <div data-emoji-all>
            ${section("frequent", "Frequently used", "")}
            ${groups.map((g, i) => section(i, g.name, g.emoji.map(button).join(""))).join("")}
          </div>
        </div>
        <div class="flex h-12 shrink-0 items-center gap-2 border-t border-line px-3" data-emoji-preview>
          <span class="text-2xl leading-none" data-emoji-preview-char>👍</span>
          <span class="truncate text-[13px] font-bold text-fg-strong" data-emoji-preview-name>Pick an emoji</span>
        </div>
      </div>`;
    this.button = button;
    this.index = groups.flatMap((g) => g.emoji).map((e) => ({ entry: e, text: `${e[2]} ${e[1].toLowerCase()}` }));
    this.byChar = new Map(this.index.map((i) => [i.entry[0], i.entry]));

    const search = this.el.querySelector("[data-emoji-search]");
    search.addEventListener("input", () => this.search(search.value));
    search.addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      const first = this.el.querySelector(search.value.trim() ? "[data-emoji-result-grid] [data-emoji]" : "[data-emoji]");
      if (first) this.pick(first.dataset.emoji);
    });
    this.el.addEventListener("click", (event) => {
      const emoji = event.target.closest("[data-emoji]");
      if (emoji) return this.pick(emoji.dataset.emoji);
      const tab = event.target.closest("[data-emoji-tab]");
      if (tab) {
        search.value = "";
        this.search("");
        const target = this.el.querySelector(`[data-group="${tab.dataset.emojiTab}"]`);
        this.el.querySelector("[data-emoji-scroll]").scrollTop = target.offsetTop;
      }
    });
    const preview = (event) => {
      const emoji = event.target.closest?.("[data-emoji]");
      if (!emoji) return;
      this.el.querySelector("[data-emoji-preview-char]").textContent = emoji.dataset.emoji;
      this.el.querySelector("[data-emoji-preview-name]").textContent = `:${emoji.dataset.name}:`;
    };
    this.el.addEventListener("mouseover", preview);
    this.el.addEventListener("focusin", preview);
    this.el.addEventListener("toggle", (event) => {
      if (event.newState === "closed") {
        this.closedAt = performance.now();
        this.closedAnchor = this.anchor;
      }
    });
  },

  renderFrequent() {
    const counts = store.get("emoji-frequent", {});
    const used = Object.keys(counts).sort((a, b) => counts[b] - counts[a]);
    const list = [...new Set([...used, ...DEFAULT_FREQUENT])].filter((e) => this.byChar.has(e)).slice(0, FREQUENT_SHOWN);
    this.el.querySelector('[data-group="frequent"] .grid').innerHTML = list.map((e) => this.button(this.byChar.get(e))).join("");
  },

  search(query) {
    query = query.trim().toLowerCase().replace(/^:|:$/g, "");
    const results = this.el.querySelector("[data-emoji-results]");
    this.el.querySelector("[data-emoji-all]").hidden = !!query;
    this.el.querySelector("[data-emoji-tabs]").classList.toggle("invisible", !!query);
    results.hidden = !query;
    if (!query) return;
    // Best first: an exact shortcode, a shortcode or name that starts with the query, a word
    // that does, then anything containing it. Ties keep Unicode's order.
    const rank = ({ entry: [, name, codes], text }) => {
      const shortcodes = codes.split(" ");
      if (shortcodes.includes(query)) return 0;
      if (shortcodes.some((c) => c.startsWith(query)) || name.toLowerCase().startsWith(query)) return 1;
      if (text.split(/[\s_-]+/).some((w) => w.startsWith(query))) return 2;
      return text.includes(query) ? 3 : null;
    };
    const found = this.index
      .map((item, order) => ({ item, order, score: rank(item) }))
      .filter((r) => r.score !== null)
      .sort((a, b) => a.score - b.score || a.order - b.order)
      .slice(0, 180)
      .map((r) => r.item);
    this.el.querySelector("[data-emoji-result-grid]").innerHTML = found.map((i) => this.button(i.entry)).join("");
    this.el.querySelector("[data-emoji-none]").hidden = found.length > 0;
  },

  position() {
    const rect = this.anchor.getBoundingClientRect();
    const { offsetWidth: width, offsetHeight: height } = this.el;
    const margin = 8;
    let left = Math.min(rect.right - width, window.innerWidth - width - margin);
    left = Math.max(margin, left);
    let top = rect.bottom + 4;
    if (top + height > window.innerHeight - margin) top = Math.max(margin, rect.top - height - 4);
    Object.assign(this.el.style, { inset: "auto", left: `${left}px`, top: `${top}px` });
  },

  pick(emoji) {
    const counts = store.get("emoji-frequent", {});
    counts[emoji] = (counts[emoji] ?? 0) + 1;
    store.set("emoji-frequent", counts);
    const anchor = this.anchor;
    this.el.hidePopover();
    if (anchor.dataset.emojiPicker === "react") {
      htmx.ajax("POST", anchor.dataset.reactUrl, {
        source: anchor,
        target: anchor.dataset.reactTarget,
        swap: "outerHTML",
        values: { emoji },
      });
    } else {
      const textarea = anchor.closest("form").querySelector("textarea[data-composer]");
      replaceRange(textarea, textarea.selectionStart, textarea.selectionEnd, emoji);
    }
  },
};

document.addEventListener("click", (event) => {
  const anchor = event.target.closest?.("[data-emoji-picker]");
  if (anchor) emojiPicker.open(anchor);
});

// Profile hover cards --------------------------------------------------------------------------
// [data-profile-card="<card url>"] on names and avatars: hovering (after a short delay) or
// clicking shows the member's card in #profile-card (chat/shell.html). Cards are cached per page.

const profileCard = {
  el: null,
  cache: new Map(),
  anchor: null,
  showTimer: null,
  hideTimer: null,

  async show(anchor) {
    this.el ??= document.getElementById("profile-card");
    if (!this.el) return;
    clearTimeout(this.hideTimer);
    if (this.anchor === anchor && this.el.matches(":popover-open")) return;
    const url = anchor.dataset.profileCard;
    if (!this.cache.has(url)) {
      const response = await fetch(url, { headers: { "HX-Request": "true" } });
      if (!response.ok) return;
      this.cache.set(url, await response.text());
    }
    this.anchor = anchor;
    this.el.innerHTML = this.cache.get(url);
    htmx.process(this.el);
    if (!this.el.matches(":popover-open")) this.el.showPopover();
    this.position();
  },

  position() {
    const rect = this.anchor.getBoundingClientRect();
    const { offsetWidth: width, offsetHeight: height } = this.el;
    const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8));
    let top = rect.bottom + 6;
    if (top + height > window.innerHeight - 8) top = Math.max(8, rect.top - height - 6);
    Object.assign(this.el.style, { inset: "auto", left: `${left}px`, top: `${top}px` });
  },

  hideSoon() {
    clearTimeout(this.showTimer);
    clearTimeout(this.hideTimer);
    this.hideTimer = setTimeout(() => this.hide(), 250);
  },

  hide() {
    if (this.el?.matches(":popover-open")) this.el.hidePopover();
    this.anchor = null;
  },
};

document.addEventListener("mouseover", (event) => {
  const anchor = event.target.closest?.("[data-profile-card]");
  if (anchor) {
    clearTimeout(profileCard.hideTimer);
    clearTimeout(profileCard.showTimer);
    profileCard.showTimer = setTimeout(() => profileCard.show(anchor), 500);
  } else if (event.target.closest?.("#profile-card")) {
    clearTimeout(profileCard.hideTimer);
  }
});
document.addEventListener("mouseout", (event) => {
  const from = event.target.closest?.("[data-profile-card], #profile-card");
  if (from && !from.contains(event.relatedTarget)) profileCard.hideSoon();
});
document.addEventListener("click", (event) => {
  const anchor = event.target.closest?.("[data-profile-card]");
  if (anchor) {
    clearTimeout(profileCard.showTimer);
    profileCard.show(anchor);
  } else if (!event.target.closest?.("#profile-card")) {
    profileCard.hide();
  } else if (event.target.closest("a, button")) {
    profileCard.hide();
  }
});
document.addEventListener("keydown", (event) => event.key === "Escape" && profileCard.hide());

// The profile pane shares #thread-pane. Closing it empties the pane, and if a thread's URL
// was showing, goes back to the conversation's.
document.addEventListener("click", (event) => {
  if (!event.target.closest?.("[data-close-pane]")) return;
  document.getElementById("thread-pane").replaceChildren();
  const path = location.pathname.replace(/messages\/\d+\/thread\/$/, "");
  if (path !== location.pathname) history.pushState({}, "", path);
});

// Quick switcher -------------------------------------------------------------------------------
// Ctrl+K (⌘K) opens the top bar's search. Enter jumps to the first match; arrows move.

document.addEventListener("keydown", (event) => {
  if (modKey(event) && event.key.toLowerCase() === "k") {
    const button = document.querySelector("[data-switcher]");
    if (!button) return;
    event.preventDefault();
    button.click();
    return;
  }
  const input = event.target.closest?.("input[data-switcher-input]");
  const list = document.querySelector("[data-switcher-list]");
  if (!list || !(input || event.target.closest?.("[data-switcher-list]"))) return;
  const items = [...list.querySelectorAll("li:not([hidden]) :is(a, button)")];
  const index = items.indexOf(document.activeElement);
  if (input && event.key === "Enter") {
    event.preventDefault();
    items[0]?.click();
  } else if (event.key === "ArrowDown") {
    event.preventDefault();
    items[Math.min(index + 1, items.length - 1)]?.focus();
  } else if (event.key === "ArrowUp") {
    event.preventDefault();
    if (index <= 0) document.querySelector("input[data-switcher-input]")?.focus();
    else items[index - 1].focus();
  }
});

// Lists, sections and menus --------------------------------------------------------------------

// List filter: <input data-filter="#list"> hides the list's <li data-filter-text> items that don't match.
document.addEventListener("input", (event) => {
  const input = event.target.closest?.("input[data-filter]");
  if (!input) return;
  const query = input.value.trim().toLowerCase();
  for (const item of document.querySelectorAll(`${input.dataset.filter} [data-filter-text]`)) {
    item.hidden = !item.dataset.filterText.includes(query);
  }
});

// Collapsible sidebar sections: <details data-remember="key"> keeps its open state across pages.
htmx.onLoad((root) => {
  for (const details of root.querySelectorAll?.("details[data-remember]") ?? []) {
    if (store.get(`open:${details.dataset.remember}`, true) === false) details.open = false;
  }
});
document.addEventListener(
  "toggle",
  (event) => {
    const details = event.target;
    if (details instanceof HTMLDetailsElement && details.dataset.remember) {
      store.set(`open:${details.dataset.remember}`, details.open);
    }
  },
  true,
);

// Menus are <details data-menu>: picking an item or clicking anywhere outside closes them.
document.addEventListener("click", (event) => {
  for (const menu of document.querySelectorAll("details[data-menu][open]")) {
    const inside = menu.contains(event.target);
    const onToggle = inside && event.target.closest("summary")?.parentElement === menu;
    if (!inside || (!onToggle && event.target.closest("a, button"))) menu.open = false;
  }
});

// Closing the thread pane empties it (so it hides) and restores the conversation URL.
document.addEventListener("click", (event) => {
  const button = event.target.closest?.("[data-close-thread]");
  if (!button) return;
  document.getElementById("thread-pane").replaceChildren();
  history.pushState({}, "", button.dataset.closeThread);
});

// Live updates ---------------------------------------------------------------------------------

// After the event stream reconnects, fetch messages posted while it was down. Edits and
// deletes made in that window show up on the next page load.
document.addEventListener("htmx:sseOpen", (event) => {
  const live = event.target.closest?.("[data-live]");
  if (!live) return;
  if (!live.dataset.connected) {
    live.dataset.connected = "true";
    return;
  }
  const list = document.getElementById("messages");
  if (!list?.dataset.messagesUrl) return;
  const articles = list.querySelectorAll("article[id^='message-']");
  const lastId = articles.length ? articles[articles.length - 1].id.replace("message-", "") : "0";
  htmx.ajax("GET", `${list.dataset.messagesUrl}?after=${lastId}`, { target: list, swap: "beforeend" });
});

// Live updates arrive as out-of-band HTML (chat.views.render_event). Drop the parts whose
// target isn't on this page (a thread that isn't open, a message outside the loaded history,
// the DM list of the sidebar tab that isn't showing) so htmx doesn't log oobErrorNoTarget for
// each, then swap the rest.
document.addEventListener("htmx:sseBeforeMessage", (event) => {
  if (event.detail.type !== "oob") return;
  event.preventDefault();
  const template = document.createElement("template");
  template.innerHTML = event.detail.data;
  // Iterate children directly: `:scope` doesn't match anything on a DocumentFragment.
  for (const element of [...template.content.children]) {
    const value = element.getAttribute("hx-swap-oob");
    if (value === null) continue;
    const selector = value.includes(":") ? value.slice(value.indexOf(":") + 1) : `#${element.id}`;
    if (!document.querySelector(selector)) element.remove();
  }
  if (template.content.childElementCount) htmx.swap(event.target, template.innerHTML, { swapStyle: "none" });
});
