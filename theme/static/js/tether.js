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

// Shared with editor.js, which loads after this file.
window.Tether = { store, modKey, toast, mount, get emojiData() { return emojiData; } };

// Page scripts --------------------------------------------------------------------------------
// Pages are swapped in without a page load (Navigation, below), so a script for one kind of page
// can't run once at load. Instead: Tether.mount(selector, (element, signal) => …) runs for every
// element matching `selector` that's on the page or swapped in later, once per element. `signal`
// is an AbortSignal that aborts when the element leaves the page: pass it to addEventListener
// ({ signal }) for listeners on document or window, and listen for its "abort" to clean up
// (timers, observers, saving what's unsaved). The function may also return a cleanup function.

const mounts = new Set(); // { element, controller }
const mounted = new WeakMap(); // element -> Set of the init functions already run on it

function mount(selector, init) {
  const run = (root) => {
    unmountGone();
    const found =[...(root.matches?.(selector) ? [root] : []), ...(root.querySelectorAll?.(selector) ?? [])];
    for (const element of found) {
      if (!element.isConnected) continue;
      const done = mounted.get(element) ?? new Set();
      if (done.has(init)) continue;
      done.add(init);
      mounted.set(element, done);
      const controller = new AbortController();
      mounts.add({ element, controller });
      try {
        const cleanup = init(element, controller.signal);
        if (typeof cleanup === "function") controller.signal.addEventListener("abort", cleanup);
      } catch (error) {
        console.error(error);
      }
    }
  };
  htmx.onLoad(run);
  // A script that loads after htmx's first `htmx:load` (a module) still gets the page.
  if (document.readyState !== "loading") run(document.body);
}

// Abort what was mounted on elements that left the page (any swap can remove them).
function unmountGone() {
  for (const entry of mounts) {
    if (entry.element.isConnected) continue;
    mounts.delete(entry);
    entry.controller.abort();
  }
}
for (const type of ["htmx:afterSwap", "htmx:oobAfterSwap", "htmx:historyRestore"]) document.addEventListener(type, unmountGone);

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

// Emoji picker ---------------------------------------------------------------------------------
// One popover per page (#emoji-picker in chat/shell.html), built the first time it opens from
// chat/static/chat/emoji.json. Buttons opt in with data-emoji-picker:
//   "react":  data-react-url and data-react-target; picking toggles that reaction.
//   "insert": inserts the emoji into the composer the button sits in.
//   "field":  sets the input named by data-emoji-input, and shows it in the button's [data-emoji-value].

const DEFAULT_FREQUENT = ["👍", "❤️", "😂", "🎉", "👀", "🙏", "✅", "🚀", "🙌", "🔥", "💯", "👏"];
const FREQUENT_SHOWN = 18;

// The emoji data, shared by the picker and the composer's `:` autocomplete (editor.js).
const emojiData = {
  promise: null,

  load() {
    this.promise ??= fetch(document.getElementById("emoji-picker").dataset.src)
      .then((response) => response.json())
      .then(({ groups }) => {
        this.groups = groups;
        this.index = groups.flatMap((g) => g.emoji).map((e) => ({ entry: e, text: `${e[2]} ${e[1].toLowerCase()}` }));
        this.byChar = new Map(this.index.map((i) => [i.entry[0], i.entry]));
        this.byCode = new Map();
        for (const { entry } of this.index) for (const code of entry[2].split(" ")) if (!this.byCode.has(code)) this.byCode.set(code, entry[0]);
        return this;
      });
    return this.promise;
  },

  // Best first: an exact shortcode, a shortcode or name that starts with the query, a word
  // that does, then anything containing it. Ties keep Unicode's order. Returns entries:
  // [emoji, name, "shortcode other_shortcode"].
  search(query, limit = 180) {
    query = query.trim().toLowerCase().replace(/^:|:$/g, "");
    const rank = ({ entry: [, name, codes], text }) => {
      const shortcodes = codes.split(" ");
      if (shortcodes.includes(query)) return 0;
      if (shortcodes.some((c) => c.startsWith(query)) || name.toLowerCase().startsWith(query)) return 1;
      if (text.split(/[\s_-]+/).some((w) => w.startsWith(query))) return 2;
      return text.includes(query) ? 3 : null;
    };
    return this.index
      .map((item, order) => ({ item, order, score: rank(item) }))
      .filter((r) => r.score !== null)
      .sort((a, b) => a.score - b.score || a.order - b.order)
      .slice(0, limit)
      .map((r) => r.item.entry);
  },

  // "Frequently used": counts of picks, in localStorage.
  record(emoji) {
    const counts = store.get("emoji-frequent", {});
    counts[emoji] = (counts[emoji] ?? 0) + 1;
    store.set("emoji-frequent", counts);
  },

  frequent() {
    const counts = store.get("emoji-frequent", {});
    const used = Object.keys(counts).sort((a, b) => counts[b] - counts[a]);
    return [...new Set([...used, ...DEFAULT_FREQUENT])].filter((e) => this.byChar.has(e)).slice(0, FREQUENT_SHOWN);
  },
};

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
    this.mode = { ...anchor.dataset, form: anchor.closest("form") };
    // Outside an open modal everything is inert, so the picker moves into the modal it's used from.
    const host = anchor.closest("dialog[open]") ?? document.body;
    if (this.el.parentElement !== host) host.append(this.el);
    if (!this.data) {
      this.data = await emojiData.load();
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
    const list = emojiData.frequent().map((e) => this.button(emojiData.byChar.get(e)));
    this.el.querySelector('[data-group="frequent"] .grid').innerHTML = list.join("");
  },

  search(query) {
    query = query.trim().toLowerCase().replace(/^:|:$/g, "");
    const results = this.el.querySelector("[data-emoji-results]");
    this.el.querySelector("[data-emoji-all]").hidden = !!query;
    this.el.querySelector("[data-emoji-tabs]").classList.toggle("invisible", !!query);
    results.hidden = !query;
    if (!query) return;
    const found = emojiData.search(query);
    this.el.querySelector("[data-emoji-result-grid]").innerHTML = found.map((entry) => this.button(entry)).join("");
    this.el.querySelector("[data-emoji-none]").hidden = found.length > 0;
  },

  position() {
    // A right-click menu item is about to disappear: anchor to where it was.
    const rect = this.anchor.isConnected ? this.anchor.getBoundingClientRect() : this.lastRect;
    const { offsetWidth: width, offsetHeight: height } = this.el;
    const margin = 8;
    let left = Math.min(rect.right - width, window.innerWidth - width - margin);
    left = Math.max(margin, left);
    let top = rect.bottom + 4;
    if (top + height > window.innerHeight - margin) top = Math.max(margin, rect.top - height - 4);
    Object.assign(this.el.style, { inset: "auto", left: `${left}px`, top: `${top}px` });
  },

  pick(emoji) {
    emojiData.record(emoji);
    const { mode } = this;
    this.el.hidePopover();
    if (mode.emojiPicker === "react") {
      const target = document.querySelector(mode.reactTarget);
      if (!target) return;
      // The target sits inside the page, so the request inherits the body's hx-headers.
      htmx.ajax("POST", mode.reactUrl, { source: target, target, swap: "outerHTML", values: { emoji } });
    } else if (mode.emojiPicker === "field") {
      const input = document.querySelector(mode.emojiInput);
      if (input) input.value = emoji;
      const shown = this.anchor.querySelector("[data-emoji-value]");
      if (shown) shown.textContent = emoji;
    } else {
      window.TetherEditor.insertText(mode.form.querySelector("[data-editor]"), emoji);
    }
  },
};

document.addEventListener("click", (event) => {
  const anchor = event.target.closest?.("[data-emoji-picker]");
  if (!anchor) return;
  emojiPicker.lastRect = anchor.getBoundingClientRect();
  emojiPicker.open(anchor);
});

// Profile hover cards --------------------------------------------------------------------------
// [data-profile-card="<card url>"] on names and avatars: hovering (after a short delay) shows
// the member's card in #profile-card (chat/shell.html), cached per page. Clicking opens their
// full profile in the side pane, like the card's "View profile" (the card URL minus "card/").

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
  if (anchor && !anchor.closest("[data-editor]")) {
    clearTimeout(profileCard.showTimer);
    profileCard.hide();
    openProfile(anchor.dataset.profileCard.replace(/card\/$/, ""));
    anchor.closest("dialog[open]")?.close();
  } else if (!event.target.closest?.("#profile-card")) {
    profileCard.hide();
  } else if (event.target.closest("a, button")) {
    profileCard.hide();
  }
});
document.addEventListener("keydown", (event) => event.key === "Escape" && profileCard.hide());

function openProfile(url) {
  const pane = document.getElementById("thread-pane");
  if (pane) htmx.ajax("GET", url, { target: pane, swap: "innerHTML" });
}

// The profile pane shares #thread-pane. Closing it empties the pane, and if a thread's URL
// was showing, goes back to the conversation's.
document.addEventListener("click", (event) => {
  if (!event.target.closest?.("[data-close-pane]")) return;
  document.getElementById("thread-pane").replaceChildren();
  const path = location.pathname.replace(/p\d{16}\/thread\/$/, "");
  const url = new URL(location.href);
  url.searchParams.delete("task"); // A list's task pane (tasks.js).
  if (path !== location.pathname || url.search !== location.search) history.pushState({ htmx: true }, "", path + url.search);
});

// Link embeds (chat.embeds): a YouTube card's thumbnail turns into the player when clicked, so
// nobody's browser contacts YouTube until they ask it to.
document.addEventListener("click", (event) => {
  const button = event.target.closest?.("[data-video-embed]");
  if (!button) return;
  const frame = document.createElement("iframe");
  frame.src = button.dataset.videoEmbed;
  frame.title = button.getAttribute("aria-label") || "Video";
  frame.allow = "autoplay; encrypted-media; picture-in-picture; fullscreen";
  frame.allowFullscreen = true;
  frame.referrerPolicy = "strict-origin-when-cross-origin";
  frame.className = "size-full";
  button.replaceWith(frame);
});

// Right-click menus ----------------------------------------------------------------------------
// Right-clicking a [data-context-menu="<url>"] element (messages, people, sidebar channels and
// DMs) fetches its menu from the server and shows it at the pointer in #context-menu. The
// browser's own menu still appears in the editor, on inputs, and when text is selected.

const contextMenu = {
  el: null,

  async open(url, x, y, anchor = null) {
    this.el ??= document.getElementById("context-menu");
    if (!this.el) return;
    if (!this.watching) {
      this.watching = true;
      this.el.addEventListener("toggle", (event) => {
        if (event.newState === "closed") this.setAnchor(null);
      });
    }
    const response = await fetch(url, { headers: { "HX-Request": "true", "HX-Current-URL": location.href } });
    if (!response.ok) return;
    this.el.innerHTML = await response.text();
    htmx.process(this.el);
    this.place(x, y, anchor);
  },

  // A menu built on the page rather than fetched: `items` are { label, onSelect, danger } or
  // null for a divider (documents.js: an image in a canvas).
  show(items, x, y) {
    this.el ??= document.getElementById("context-menu");
    if (!this.el) return;
    const menu = document.createElement("div");
    menu.setAttribute("role", "menu");
    menu.className = "w-56 py-2";
    for (const item of items) {
      if (!item) {
        menu.insertAdjacentHTML("beforeend", '<div class="my-2 border-t border-line"></div>');
        continue;
      }
      const button = document.createElement("button");
      button.type = "button";
      button.setAttribute("role", "menuitem");
      button.textContent = item.label;
      button.className = `flex w-full items-center gap-2 px-4 py-1.5 text-left text-[15px] outline-none ${
        item.danger ? "text-danger hover:bg-danger hover:text-white focus:bg-danger focus:text-white" : "hover:bg-link hover:text-white focus:bg-link focus:text-white"
      }`;
      button.addEventListener("click", item.onSelect);
      menu.append(button);
    }
    this.el.replaceChildren(menu);
    this.place(x, y, null);
  },

  place(x, y, anchor) {
    if (!this.el.matches(":popover-open")) this.el.showPopover();
    const { offsetWidth: width, offsetHeight: height } = this.el;
    const left = Math.max(8, Math.min(x, window.innerWidth - width - 8));
    const top = Math.max(8, Math.min(y, window.innerHeight - height - 8));
    Object.assign(this.el.style, { inset: "auto", left: `${left}px`, top: `${top}px` });
    this.el.querySelector("[role=menuitem]")?.focus({ preventScroll: true });
    this.openedAt = performance.now();
    this.setAnchor(anchor);
  },

  // The button a dropdown hangs from shows it's open.
  setAnchor(anchor) {
    this.anchor?.removeAttribute("aria-expanded");
    this.anchor = anchor;
    anchor?.setAttribute("aria-expanded", "true");
  },

  close() {
    if (this.el?.matches(":popover-open")) this.el.hidePopover();
  },
};

window.Tether.contextMenu = contextMenu;

document.addEventListener("contextmenu", (event) => {
  if (event.defaultPrevented) return; // A page script showed its own menu (documents.js).
  const target = event.target.closest?.("[data-context-menu]");
  if (!target || event.target.closest("[data-editor], input, textarea") || getSelection().toString()) return;
  event.preventDefault();
  profileCard.hide();
  contextMenu.close();
  contextMenu.open(target.dataset.contextMenu, event.clientX, event.clientY);
});
document.addEventListener("click", (event) => {
  if (event.target.closest?.("[data-dropdown]:not(#context-menu *)")) return; // Handled below.
  const inMenu = event.target.closest?.("#context-menu");
  if (!inMenu || event.target.closest("a, button:not([aria-haspopup])")) contextMenu.close();
});

// [data-dropdown="<url>"] buttons (a conversation's + tab and its folders) open the same kind of
// server-rendered menu, under the button. A second click closes it.
document.addEventListener("click", (event) => {
  const button = event.target.closest?.("[data-dropdown]");
  if (!button || button.closest("#context-menu")) return;
  event.preventDefault();
  const wasOpen = contextMenu.el?.matches(":popover-open") && contextMenu.anchor === button;
  contextMenu.close();
  if (wasOpen) return;
  const rect = button.getBoundingClientRect();
  contextMenu.open(button.dataset.dropdown, rect.left, rect.bottom + 4, button);
});
document.addEventListener("keydown", (event) => {
  if (!contextMenu.el?.matches(":popover-open")) return;
  if (event.key === "Escape") return contextMenu.close();
  if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
  // Arrow keys move through the items that are showing (including an open submenu's).
  event.preventDefault();
  const items = [...contextMenu.el.querySelectorAll("[role=menuitem]")].filter((item) => item.offsetParent);
  const index = items.indexOf(document.activeElement);
  items[(index + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length]?.focus();
});
window.addEventListener("blur", () => contextMenu.close());
// Scrolling the page underneath closes it, except for the scroll that brought the item into view.
document.addEventListener(
  "scroll",
  (event) => {
    if (performance.now() - (contextMenu.openedAt ?? 0) > 300 && !event.target.closest?.("#context-menu")) contextMenu.close();
  },
  true,
);

// Submenus open to the right, or to the left when there's no room.
document.addEventListener("mouseover", (event) => {
  const submenu = event.target.closest?.("[data-submenu]");
  if (!submenu) return;
  const panel = submenu.querySelector("[data-submenu-panel]");
  const flip = submenu.getBoundingClientRect().right + 260 > window.innerWidth;
  panel.classList.toggle("left-full", !flip);
  panel.classList.toggle("right-full", flip);
});

// [data-copy="text"] copies its value, then says so.
document.addEventListener("click", async (event) => {
  const button = event.target.closest?.("[data-copy]");
  if (!button) return;
  try {
    await navigator.clipboard.writeText(button.dataset.copy);
    toast("Copied");
  } catch {
    toast("Couldn't copy");
  }
});

function toast(text) {
  const el = document.getElementById("toast");
  if (!el) return;
  el.textContent = text;
  if (!el.matches(":popover-open")) el.showPopover();
  Object.assign(el.style, { inset: "auto", left: "50%", bottom: "24px", transform: "translateX(-50%)" });
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => el.matches(":popover-open") && el.hidePopover(), 1600);
}

// The rail's To-do sidebar (#todo-panel, chat/shell.html) lists every list with its open
// count, so any list's change re-fetches it: yours (HX-Trigger: tether:tasks-changed) or someone
// else's (a `doc` live event for a list), and once a minute anyway.
function refreshTodo() {
  const panel = document.getElementById("todo-panel");
  if (!panel) return;
  const url = `${panel.dataset.refreshUrl}?current=${encodeURIComponent(panel.dataset.current || "")}`; // Keeps the open list highlighted.
  htmx.ajax("GET", url, { target: panel, swap: "outerHTML" });
}
document.addEventListener("tether:tasks-changed", refreshTodo);
document.addEventListener("tether:doc", (event) => event.detail.kind === "list" && refreshTodo());
setInterval(() => document.visibilityState === "visible" && refreshTodo(), 60_000);

// A conversation's tabs changed (chat.tabs): here (HX-Trigger), or elsewhere (a live `tabs`
// event naming the conversation). Re-fetch the bar, keeping the open tab highlighted.
document.addEventListener("tether:tabs-changed", (event) => {
  const nav = document.getElementById("conversation-tabs");
  const changed = event.detail?.conversation;
  if (!nav || (changed && changed !== nav.dataset.conversation)) return;
  const url = `${nav.dataset.refreshUrl}?active=${encodeURIComponent(nav.dataset.activeTab)}`;
  htmx.ajax("GET", url, { target: nav, swap: "outerHTML" });
});

// Modals close themselves when the server says the job is done (HX-Trigger: tether:close-modal).
document.addEventListener("tether:close-modal", () => document.querySelector("dialog[data-modal][open]")?.close());

// Sidebar sections: drag a channel or DM ([draggable][data-move-url]) onto a section
// ([data-section-drop]) to move it there. A DM dropped on Channels (or the other way round)
// goes back to its own default section.
let dragged = null;
document.addEventListener("dragstart", (event) => {
  dragged = event.target.closest?.("[data-move-url]");
  if (!dragged) return;
  event.dataTransfer.effectAllowed = "move";
  event.dataTransfer.setData("text/plain", dragged.querySelector("a")?.href ?? "");
  dragged.classList.add("opacity-40");
});
document.addEventListener("dragend", () => {
  dragged?.classList.remove("opacity-40");
  dragged = null;
  for (const el of document.querySelectorAll("[data-section-drop].bg-sidebar-hover")) el.classList.remove("bg-sidebar-hover");
});
document.addEventListener("dragover", (event) => {
  const section = dragged && event.target.closest?.("[data-section-drop]");
  if (!section) return;
  event.preventDefault();
  for (const el of document.querySelectorAll("[data-section-drop]")) el.classList.toggle("bg-sidebar-hover", el === section);
});
document.addEventListener("drop", (event) => {
  const section = dragged && event.target.closest?.("[data-section-drop]");
  if (!section) return;
  event.preventDefault();
  htmx.ajax("POST", dragged.dataset.moveUrl, {
    source: section,
    target: "#sidebar-nav",
    swap: "outerHTML",
    values: { section: section.dataset.sectionDrop },
  });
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

// Resizable panes ------------------------------------------------------------------------------
// Drag a [data-resize] handle (<c-pane-resizer>) to resize the sidebar or the thread pane. The
// width is a CSS variable on [data-panes], saved in a cookie so the server renders it on the next
// page (tether/panes.py, which allows the same limits). Arrow keys resize, double click resets.

const PANES = {
  sidebar: { selector: "#sidebar", min: 180, max: 520, edge: "right" },
  thread: { selector: "#thread-pane", min: 300, max: 900, edge: "left" },
};
const MAIN_MIN_WIDTH = 360; // Never squeeze the messages narrower than this.

function paneWidth(name, width) {
  const card = document.querySelector("[data-panes]");
  const other = card.querySelector(PANES[name === "sidebar" ? "thread" : "sidebar"].selector);
  const room = card.clientWidth - (other?.offsetWidth ?? 0) - MAIN_MIN_WIDTH;
  const { min, max } = PANES[name];
  return Math.round(Math.max(min, Math.min(width, max, room)));
}

function setPaneWidth(handle, width, { save = false } = {}) {
  const name = handle.dataset.resize;
  const value = paneWidth(name, width);
  document.querySelector("[data-panes]").style.setProperty(`--${name}-w`, `${value}px`);
  handle.setAttribute("aria-valuenow", value);
  if (save) document.cookie = `pane_${name}=${value}; path=/; max-age=31536000; samesite=lax`;
}

function resetPaneWidth(handle) {
  const name = handle.dataset.resize;
  document.querySelector("[data-panes]").style.removeProperty(`--${name}-w`);
  handle.removeAttribute("aria-valuenow");
  document.cookie = `pane_${name}=; path=/; max-age=0; samesite=lax`;
}

const paneOf = (handle) => document.querySelector(PANES[handle.dataset.resize].selector);

document.addEventListener("pointerdown", (event) => {
  const handle = event.target.closest?.("[data-resize]");
  if (!handle || event.button !== 0) return;
  event.preventDefault(); // No text selection or focus change while dragging.
  const startX = event.clientX;
  const startWidth = paneOf(handle).getBoundingClientRect().width;
  const sign = PANES[handle.dataset.resize].edge === "right" ? 1 : -1;
  handle.setPointerCapture(event.pointerId); // Keeps the drag over iframes and off-window.
  handle.dataset.dragging = "";
  document.documentElement.classList.add("cursor-col-resize", "select-none");

  const move = (e) => setPaneWidth(handle, startWidth + sign * (e.clientX - startX));
  const end = (e) => {
    handle.removeEventListener("pointermove", move);
    handle.removeEventListener("pointerup", end);
    handle.removeEventListener("pointercancel", end);
    delete handle.dataset.dragging;
    document.documentElement.classList.remove("cursor-col-resize", "select-none");
    if (e.clientX !== startX) setPaneWidth(handle, startWidth + sign * (e.clientX - startX), { save: true });
  };
  handle.addEventListener("pointermove", move);
  handle.addEventListener("pointerup", end);
  handle.addEventListener("pointercancel", end);
});

document.addEventListener("dblclick", (event) => {
  const handle = event.target.closest?.("[data-resize]");
  if (handle) resetPaneWidth(handle);
});

document.addEventListener("keydown", (event) => {
  const handle = event.target.closest?.("[data-resize]");
  if (!handle || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  event.preventDefault();
  const step = (event.shiftKey ? 64 : 16) * (event.key === "ArrowRight" ? 1 : -1);
  const sign = PANES[handle.dataset.resize].edge === "right" ? 1 : -1;
  setPaneWidth(handle, paneOf(handle).getBoundingClientRect().width + sign * step, { save: true });
});

htmx.onLoad((root) => {
  for (const handle of root.querySelectorAll?.("[data-resize]") ?? []) {
    const { min, max } = PANES[handle.dataset.resize];
    handle.setAttribute("aria-valuemin", min);
    handle.setAttribute("aria-valuemax", max);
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

// Menus open downwards, but flip up when they'd be cut off by the bottom of their scroll area
// (the newest messages) or the window.
document.addEventListener(
  "toggle",
  (event) => {
    const menu = event.target;
    if (!(menu instanceof HTMLDetailsElement) || !menu.hasAttribute("data-menu") || !menu.open) return;
    const panel = menu.querySelector(":scope > :not(summary)");
    if (!panel || getComputedStyle(panel).position !== "absolute" || panel.classList.contains("bottom-0")) return;
    panel.style.removeProperty("top");
    panel.style.removeProperty("bottom");
    const bottom = Math.min(window.innerHeight, menu.closest("[data-scroller]")?.getBoundingClientRect().bottom ?? Infinity);
    if (panel.getBoundingClientRect().bottom > bottom - 4) {
      Object.assign(panel.style, { top: "auto", bottom: "100%" });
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
  history.pushState({ htmx: true }, "", button.dataset.closeThread); // htmx restores it on Back.
});

// Activity tab: the filter chips (All, Mentions, Threads, Reactions) hide other kinds, and
// "Only show unread" hides read items. Read items are always listed otherwise.
document.addEventListener("click", (event) => {
  const chip = event.target.closest?.("[data-activity-filter]");
  if (!chip) return;
  for (const other of chip.parentElement.children) other.setAttribute("aria-pressed", String(other === chip));
  applyActivityFilter();
});
function applyActivityFilter() {
  const kind = document.querySelector("[data-activity-filter][aria-pressed=true]")?.dataset.activityFilter ?? "all";
  const unreadOnly = !!document.querySelector("input[data-activity-unread-only]")?.checked;
  let shown = 0;
  for (const item of document.querySelectorAll("#activity-list [data-activity-kind]")) {
    item.hidden = (kind !== "all" && item.dataset.activityKind !== kind) || (unreadOnly && !item.hasAttribute("data-activity-unread"));
    if (!item.hidden) shown++;
  }
  const none = document.querySelector("#activity-list [data-activity-none]");
  if (none) none.hidden = shown > 0;
}
htmx.onLoad((root) => {
  const toggle = root.querySelector?.("input[data-activity-unread-only]");
  if (toggle) toggle.checked = store.get("activity-unread-only", false);
  if (root.querySelector?.("#activity-list")) applyActivityFilter();
});
document.addEventListener("change", (event) => {
  const toggle = event.target.closest?.("input[data-activity-unread-only]");
  if (!toggle) return;
  store.set("activity-unread-only", toggle.checked);
  applyActivityFilter();
});
document.addEventListener("htmx:oobAfterSwap", (event) => event.detail.target?.id === "activity-list" && applyActivityFilter());

// The floating day label: shows the label of the last day divider scrolled past the top of the
// message list, and is pushed up by the next divider as it arrives, as in Slack. Dividers
// themselves aren't sticky: sticky siblings would all pile up at the top.
function updateDayFloat(scroller) {
  const float = scroller.parentElement.querySelector(":scope > [data-day-float]");
  if (!float) return;
  const top = scroller.getBoundingClientRect().top;
  const pill = float.firstElementChild;
  let current = null;
  let next = null;
  for (const divider of scroller.querySelectorAll("[data-day-divider]")) {
    if (divider.getBoundingClientRect().top < top) current = divider;
    else {
      next = divider;
      break;
    }
  }
  float.hidden = !current;
  if (!current) return;
  pill.textContent = current.dataset.dayDivider;
  const bottom = top + float.offsetTop + float.offsetHeight + 4;
  const push = next ? Math.min(0, next.getBoundingClientRect().top - bottom) : 0;
  float.style.transform = push ? `translateY(${push}px)` : "";
}
let dayFloatFrame = 0;
document.addEventListener(
  "scroll",
  (event) => {
    const scroller = event.target.closest?.("[data-scroller]");
    if (!scroller) return;
    cancelAnimationFrame(dayFloatFrame);
    dayFloatFrame = requestAnimationFrame(() => updateDayFloat(scroller));
  },
  true,
);
htmx.onLoad(() => {
  for (const scroller of document.querySelectorAll("[data-scroller]")) updateDayFloat(scroller);
});
window.addEventListener("resize", () => {
  for (const scroller of document.querySelectorAll("[data-scroller]")) updateDayFloat(scroller);
});

// Jumping to a message (from Activity, a notification or a permalink): ?message=<ts> or ?reply=<ts> marks
// it data-highlight. Scroll it into view and flash it.
htmx.onLoad((root) => {
  const target = root.querySelector?.("[data-highlight]");
  if (!target) return;
  requestAnimationFrame(() => target.scrollIntoView({ block: "center" }));
  target.classList.add("highlight-flash");
});

// Notifications --------------------------------------------------------------------------------
// The live stream sends `notify` events (chat.notify.notification_for) as JSON. Each plays a
// chime, unless you're looking at that conversation, and shows a desktop notification while the
// page isn't in front (if the browser allows it). Both can be turned off in Preferences.

// The chime is synthesized, so there's no sound file: two soft sine notes. Browsers only allow
// audio after the person has interacted with the page, so the AudioContext starts on the first
// click or key press and stays running in the background.
const chime = {
  context: null,

  unlock() {
    if (!window.AudioContext) return;
    this.context ??= new AudioContext();
    if (this.context.state === "suspended") this.context.resume();
  },

  play() {
    if (!this.context || this.context.state !== "running") return;
    const now = this.context.currentTime;
    for (const [frequency, start] of [[880, 0], [1318.5, 0.11]]) {
      const oscillator = this.context.createOscillator();
      const gain = this.context.createGain();
      oscillator.type = "sine";
      oscillator.frequency.value = frequency;
      gain.gain.setValueAtTime(0, now + start);
      gain.gain.linearRampToValueAtTime(0.18, now + start + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + start + 0.45);
      oscillator.connect(gain).connect(this.context.destination);
      oscillator.start(now + start);
      oscillator.stop(now + start + 0.5);
    }
  },

  // Every connected tab gets the same event; only the first to take this lock plays it.
  playOnce(tag) {
    // A tab that can't play (no click yet) leaves the lock for one that can.
    if (!this.context || this.context.state !== "running") return;
    if (!navigator.locks) return this.play();
    navigator.locks.request(`tether-chime-${tag}`, { ifAvailable: true }, async (lock) => {
      if (!lock) return;
      this.play();
      await new Promise((resolve) => setTimeout(resolve, 3000));
    });
  },
};
for (const type of ["pointerdown", "keydown"]) document.addEventListener(type, () => chime.unlock(), { capture: true });

function showNotification(note) {
  const focused = document.visibilityState === "visible" && document.hasFocus();
  const conversation = (url) => new URL(url, location.href).pathname.split("/").slice(0, 4).join("/");
  const looking = focused && conversation(note.url) === conversation(location.href);
  const sound = store.get("notification-sound", true);
  if (sound && !looking) chime.playOnce(note.tag);
  if (!("Notification" in window) || Notification.permission !== "granted" || !store.get("notifications", true)) return;
  if (focused) return;
  // silent: the chime already played; don't add the system's sound on top.
  const notification = new Notification(note.title, { body: note.body, tag: note.tag, silent: sound });
  notification.onclick = () => {
    window.focus();
    navigate(note.url);
    notification.close();
  };
}

// Preferences: show the state that matches the browser's permission ([data-notify-state]).
function syncNotificationSettings(root = document) {
  const box = root.querySelector?.("[data-notification-settings]");
  if (!box) return;
  const state = "Notification" in window ? Notification.permission : "unsupported";
  for (const part of box.querySelectorAll("[data-notify-state]")) part.hidden = part.dataset.notifyState !== state;
  const toggle = box.querySelector("input[data-notify-toggle]");
  if (toggle) toggle.checked = store.get("notifications", true);
  const sound = box.querySelector("input[data-sound-toggle]");
  if (sound) sound.checked = store.get("notification-sound", true);
}
htmx.onLoad(syncNotificationSettings);
document.addEventListener("click", async (event) => {
  if (!event.target.closest?.("[data-notify-request]")) return;
  await Notification.requestPermission();
  syncNotificationSettings();
});
document.addEventListener("change", (event) => {
  const toggle = event.target.closest?.("input[data-notify-toggle]");
  if (toggle) store.set("notifications", toggle.checked);
  const sound = event.target.closest?.("input[data-sound-toggle]");
  if (sound) store.set("notification-sound", sound.checked);
});
document.addEventListener("click", (event) => {
  if (!event.target.closest?.("[data-sound-test]")) return;
  chime.unlock();
  chime.play();
});

// Navigation -----------------------------------------------------------------------------------
// Moving between pages of a workspace swaps #workspace-view (the rail, the sidebar, the main pane
// and the thread pane, chat/shell.html) instead of loading a new page, as in Slack: the top bar,
// the popovers, the live connection and the scripts stay. The server renders only that region
// and says where it goes (tether/navigation.py).
//
// - Links are boosted (hx-boost on <body>), but only links to this workspace's pages. Other
//   workspaces, files, downloads and everything outside /w/<slug>/ load normally, as do links
//   that open elsewhere (target, Ctrl or ⌘ click). Forms aren't boosted unless they say
//   hx-boost="true" (those that answer with a redirect to a page: open a DM, join, leave).
// - An htmx request answered with HX-Redirect to a page here (a new channel, a new canvas)
//   navigates too, and so does clicking a desktop notification.
// - htmx's history cache is off: its snapshots of live pages would be stale (and drawings and
//   editors don't survive being serialized). Back and forward fetch the page again and swap it
//   the same way.
// - Before a swap, `tether:navigate` fires on document: a last chance to send what the page
//   being left still owes (typing.js). Page scripts clean up through Tether.mount's signal.

const VIEW = "#workspace-view";
htmx.config.historyCacheSize = 0;
htmx.config.scrollIntoViewOnBoost = false; // The body doesn't scroll; the swapped panes do.
try {
  sessionStorage.removeItem("htmx-history-cache"); // Snapshots saved before the cache was off.
} catch {}

// Workspace URLs that aren't pages: the stream, files, previews, JSON.
const NOT_PAGES = /^(?:events|uploads|embeds)\/|\.(?:json|svg)$|\/(?:content|scene|menu)\/$/;

function navigable(href) {
  const base = document.querySelector(VIEW)?.dataset.workspaceUrl;
  if (!base || !href) return false;
  let url;
  try {
    url = new URL(href, location.href);
  } catch {
    return false;
  }
  return (
    url.origin === location.origin &&
    url.pathname.startsWith(base) &&
    !url.searchParams.has("download") &&
    !NOT_PAGES.test(url.pathname.slice(base.length))
  );
}

function navigate(href) {
  if (!navigable(href)) return void location.assign(href);
  htmx.ajax("GET", href, { target: VIEW, swap: "innerHTML", headers: { "HX-Boosted": "true" } });
}
window.Tether.navigate = navigate;

const isNavigation = (config) =>
  config?.headers?.["HX-Boosted"] === "true" || config?.headers?.["HX-History-Restore-Request"] === "true";

// Which links and forms are boosted is decided as htmx first sees them.
document.addEventListener("htmx:beforeProcessNode", (event) => {
  const elt = event.target;
  if (!(elt instanceof HTMLAnchorElement || elt instanceof HTMLFormElement) || elt.hasAttribute("hx-boost")) return;
  const page =
    elt instanceof HTMLAnchorElement &&
    !elt.hasAttribute("download") &&
    !elt.closest("[contenteditable]") && // Links being edited (an edit box, a canvas).
    navigable(elt.getAttribute("href") && elt.href);
  if (!page) elt.setAttribute("hx-boost", "false");
});
// htmx leaves Ctrl and ⌘ clicks to the browser; Shift and Alt (new window, download) too.
document.addEventListener(
  "click",
  (event) => {
    if ((event.shiftKey || event.altKey) && event.target.closest?.("a[href]")) event.stopPropagation();
  },
  true,
);

// Only the latest navigation counts: a slow page mustn't replace the one clicked after it.
let navigationRequest = null;
document.addEventListener("htmx:beforeSend", (event) => {
  const { xhr, requestConfig } = event.detail;
  if (!isNavigation(requestConfig) || requestConfig.verb !== "get") return;
  if (navigationRequest && navigationRequest !== xhr) navigationRequest.abort();
  navigationRequest = xhr;
  showPending(event.detail.elt, xhr);
});

// Answer the click before the server does: the clicked item lights up, and a slow page gets a
// progress bar (both styled from these attributes, styles.css).
function showPending(link, xhr) {
  const clear = () => document.querySelectorAll("[data-pending]").forEach((el) => el.removeAttribute("data-pending"));
  clear();
  if (link instanceof HTMLAnchorElement) link.setAttribute("data-pending", "");
  document.documentElement.setAttribute("data-navigating", "");
  xhr.addEventListener("loadend", () => {
    if (navigationRequest !== xhr) return; // Aborted by a later click, which is still pending.
    clear();
    document.documentElement.removeAttribute("data-navigating");
  });
}

document.addEventListener("htmx:beforeOnLoad", (event) => {
  const { xhr, requestConfig } = event.detail;
  const to = xhr.getResponseHeader("HX-Redirect");
  if (!to || isNavigation(requestConfig) || !navigable(to)) return; // A navigation's own redirect is a real page load.
  event.preventDefault();
  navigate(to);
});

// No answer at all (offline, the dev server restarting): try it as a page load.
document.addEventListener("htmx:sendError", (event) => {
  const { requestConfig } = event.detail;
  if (isNavigation(requestConfig) && requestConfig.verb === "get") location.assign(requestConfig.path);
});

document.addEventListener("htmx:historyCacheMiss", (event) => {
  if (!document.querySelector(VIEW)) return;
  event.preventDefault();
  htmx.ajax("GET", event.detail.path, { target: VIEW, swap: "innerHTML", headers: { "HX-History-Restore-Request": "true" } });
});
// htmx only restores history entries it marked; the one this page was loaded in isn't yet.
if (document.querySelector(VIEW) && !history.state?.htmx) history.replaceState({ ...history.state, htmx: true }, "");

const intoView = (event) => (event.detail.target ?? event.target)?.matches?.(VIEW);
let sidebarScroll = new Map();

document.addEventListener("htmx:beforeSwap", (event) => {
  if (!event.detail.shouldSwap || !intoView(event)) return;
  document.dispatchEvent(new CustomEvent("tether:navigate"));
  // The sidebar is re-rendered (active item, unread state) but shouldn't jump.
  sidebarScroll = new Map([...document.querySelectorAll("#sidebar [id]")].filter((el) => el.scrollTop).map((el) => [el.id, el.scrollTop]));
  // What was open over the old page goes with it, as after a page load.
  document.querySelector("dialog[data-modal][open]")?.close();
  contextMenu.close();
  profileCard.hide();
  for (const id of ["suggest", "emoji-picker"]) {
    const el = document.getElementById(id);
    if (el?.matches(":popover-open")) el.hidePopover();
  }
});

document.addEventListener("htmx:afterSwap", (event) => {
  if (!intoView(event)) return;
  for (const [id, top] of sidebarScroll) {
    const el = document.getElementById(id);
    if (el) el.scrollTop = top;
  }
  const toggle = document.getElementById("nav-toggle"); // Narrow screens: close the slide-in navigation.
  if (toggle) toggle.checked = false;
});

// Live updates ---------------------------------------------------------------------------------

// One EventSource per page ([data-live] in chat/shell.html: chat.views.events_view). Its events
// are `oob` (HTML with hx-swap-oob targets) and `notify` (JSON for a desktop notification),
// plus `doc`, `tabs` and `typing` (JSON, re-dispatched as document events).
//
// Browsers open at most 6 HTTP/1.1 connections per host, and a page load waits for a free one,
// so a stream per tab stalls page loads once a few tabs are open. Instead, only visible tabs
// and one hidden tab per browser stay connected (the hidden one keeps desktop notifications
// and badges coming). The Web Locks API picks that tab: whoever holds LIVE_LOCK. Other hidden
// tabs disconnect and queue for the lock; a tab coming back into view reconnects and catches up.

const LIVE_LOCK = "tether-background-live";

const live = {
  el: null,
  source: null,
  connectedBefore: false,
  releaseLock: null,
  waitForLock: null,

  init() {
    this.el = document.querySelector("[data-live]");
    if (!this.el) return;
    document.addEventListener("visibilitychange", () => this.onVisibility());
    this.onVisibility();
  },

  // The stream follows the conversation the page shows (?open=). Moving to another page keeps the
  // stream and tells the server instead (chat.live.pages), so only a new connection reads this.
  url() {
    const url = new URL(this.el.dataset.liveUrl, location.href);
    url.searchParams.set("open", document.querySelector("main[data-open-conversation]")?.dataset.openConversation ?? "");
    return url.href;
  },

  connect() {
    if (this.source) return;
    this.paused = false;
    const url = this.url();
    const source = (this.source = new EventSource(url));
    // EventSource reconnects by itself, but to the URL it was made with: if the page has moved to
    // another conversation since, start a new connection for that one instead.
    source.addEventListener("error", () => {
      if (this.source !== source || this.url() === url) return;
      source.close();
      this.source = null;
      delete this.el.dataset.connected;
      setTimeout(() => !this.source && !this.paused && this.connect(), 1000);
    });
    this.source.addEventListener("open", () => {
      if (this.connectedBefore) this.catchUp();
      this.connectedBefore = true;
      this.el.dataset.connected = "true";
    });
    this.source.addEventListener("oob", (event) => swapLive(this.el, event.data));
    this.source.addEventListener("notify", (event) => showNotification(JSON.parse(event.data)));
    // A canvas or drawing was saved by someone else (documents.js and drawing.js listen).
    this.source.addEventListener("doc", (event) => {
      document.dispatchEvent(new CustomEvent("tether:doc", { detail: JSON.parse(event.data) }));
    });
    this.source.addEventListener("tabs", (event) => {
      document.dispatchEvent(new CustomEvent("tether:tabs-changed", { detail: JSON.parse(event.data) }));
    });
    // Someone started or stopped typing in the open conversation (typing.js shows it).
    this.source.addEventListener("typing", (event) => {
      document.dispatchEvent(new CustomEvent("tether:typing", { detail: JSON.parse(event.data) }));
    });
  },

  disconnect() {
    this.paused = true;
    this.source?.close();
    this.source = null;
    delete this.el.dataset.connected;
  },

  onVisibility() {
    if (document.visibilityState === "visible" || !navigator.locks) {
      this.waitForLock?.abort();
      this.waitForLock = null;
      this.releaseLock?.();
      this.releaseLock = null;
      this.connect();
      return;
    }
    // Hidden: stay connected only as the browser's one hidden listener.
    const hold = () => {
      this.connect();
      return new Promise((resolve) => (this.releaseLock = resolve));
    };
    navigator.locks.request(LIVE_LOCK, { ifAvailable: true }, (lock) => {
      if (lock) return hold();
      this.disconnect();
      this.waitForLock = new AbortController();
      navigator.locks.request(LIVE_LOCK, { signal: this.waitForLock.signal }, hold).catch(() => {});
    });
  },

  // After a gap (a reconnect, or a hidden tab coming back): fetch the messages posted since,
  // and refresh the sidebar and badges. Edits and deletes made in the gap show on reload.
  catchUp() {
    document.dispatchEvent(new CustomEvent("tether:reconnected"));
    const list = document.getElementById("messages");
    if (list?.dataset.messagesUrl) {
      const articles = list.querySelectorAll("article[id^='message-']");
      const lastId = articles.length ? articles[articles.length - 1].id.replace("message-", "") : "0";
      htmx.ajax("GET", `${list.dataset.messagesUrl}?after=${lastId}`, { target: list, swap: "beforeend" });
    }
    if (this.el.dataset.refreshUrl) {
      fetch(this.el.dataset.refreshUrl, { headers: { "HX-Request": "true", "HX-Current-URL": location.href } })
        .then((response) => (response.ok ? response.text() : ""))
        .then((html) => html && swapLive(this.el, html));
    }
  },
};

// Live updates arrive as out-of-band HTML (chat.views.render_event). Drop the parts whose
// target isn't on this page (a thread that isn't open, a message outside the loaded history,
// the DM list of the sidebar tab that isn't showing) so htmx doesn't log oobErrorNoTarget for
// each, then swap the rest.
function swapLive(sink, html) {
  const template = document.createElement("template");
  template.innerHTML = html;
  // Iterate children directly: `:scope` doesn't match anything on a DocumentFragment.
  for (const element of [...template.content.children]) {
    const value = element.getAttribute("hx-swap-oob");
    if (value === null) continue;
    const selector = value.includes(":") ? value.slice(value.indexOf(":") + 1) : `#${element.id}`;
    if (!document.querySelector(selector)) element.remove();
  }
  if (template.content.childElementCount) htmx.swap(sink, template.innerHTML, { swapStyle: "none" });
}

if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", () => live.init());
else live.init();
