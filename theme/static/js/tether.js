// Small behaviours that htmx doesn't cover. Loaded on every page (theme/templates/base.html).

// Tell the server the browser's timezone so it renders local times (tether/middleware.py).
(() => {
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
  if (tz && !document.cookie.split("; ").includes(`tz=${tz}`)) {
    document.cookie = `tz=${tz}; path=/; max-age=31536000; samesite=lax`;
  }
})();

// Composer: Enter sends, Shift+Enter inserts a newline. IME composition is left alone.
document.addEventListener("keydown", (event) => {
  const textarea = event.target.closest?.("textarea[data-composer]");
  if (!textarea || event.key !== "Enter" || event.shiftKey || event.isComposing) return;
  event.preventDefault();
  if (textarea.value.trim()) textarea.form.requestSubmit();
});

// Modals: a <dialog data-modal> swapped in by htmx opens itself and is removed when closed.
document.addEventListener("htmx:load", (event) => {
  const root = event.detail.elt;
  const dialogs = [root, ...(root.querySelectorAll?.("dialog[data-modal]") ?? [])];
  for (const dialog of dialogs) {
    if (!(dialog instanceof HTMLDialogElement) || !dialog.hasAttribute("data-modal")) continue;
    dialog.addEventListener("close", () => dialog.remove());
    // A click on the backdrop lands on the <dialog> itself, not its content.
    dialog.addEventListener("click", (e) => e.target === dialog && dialog.close());
    if (!dialog.open) dialog.showModal();
  }
});

// Inline message edit: focus the textarea with the caret at the end; Escape cancels.
document.addEventListener("htmx:load", (event) => {
  const textarea = event.detail.elt.querySelector?.("textarea[data-edit]");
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

// Live updates: after the event stream reconnects, fetch messages posted while it was down.
// Edits and deletes made in that window show up on the next page load.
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

// List filter: <input data-filter="#list"> hides the list's <li data-filter-text> items that don't match.
document.addEventListener("input", (event) => {
  const input = event.target.closest?.("input[data-filter]");
  if (!input) return;
  const query = input.value.trim().toLowerCase();
  for (const item of document.querySelectorAll(`${input.dataset.filter} [data-filter-text]`)) {
    item.hidden = !item.dataset.filterText.includes(query);
  }
});

// Live updates arrive as out-of-band HTML (chat.views.render_event). Drop the parts whose
// target isn't on this page (a thread that isn't open, a message outside the loaded history)
// so htmx doesn't log oobErrorNoTarget for each, then swap the rest.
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

// Closing the thread pane empties it (so it hides) and restores the conversation URL.
document.addEventListener("click", (event) => {
  const button = event.target.closest?.("[data-close-thread]");
  if (!button) return;
  document.getElementById("thread-pane").replaceChildren();
  history.pushState({}, "", button.dataset.closeThread);
});

// Menus are <details data-menu>: picking an item or clicking anywhere outside closes them.
document.addEventListener("click", (event) => {
  for (const menu of document.querySelectorAll("details[data-menu][open]")) {
    const inside = menu.contains(event.target);
    const onToggle = inside && event.target.closest("summary")?.parentElement === menu;
    if (!inside || (!onToggle && event.target.closest("a, button"))) menu.open = false;
  }
});
