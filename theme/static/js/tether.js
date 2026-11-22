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
