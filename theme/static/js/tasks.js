// To-do lists (chat/list.html, and All tasks: chat/todo.html, which has no data-doc-id and
// follows every list). The tasks (#tasks) are re-fetched, keeping the
// page's filters (its ?show= and ?label=), whenever they change: after your own action (the
// server's HX-Trigger: tether:tasks-changed) or someone else's (a `doc` live event for this
// list). An open task pane is re-fetched too, unless you're typing in it.
// Loaded with every workspace page; runs while a list page is shown (Tether.mount).

window.Tether.mount("[data-task-list]", (list, signal) => {
  function refresh() {
    const tasks = document.getElementById("tasks");
    if (tasks) htmx.ajax("GET", location.pathname + location.search, { target: tasks, swap: "outerHTML" });
  }

  // Re-fetching the pane would throw away a draft: a reply being written, a changed title, or
  // notes or a label being typed. Then the refresh waits (`stale`) until you send or leave it.
  let stale = false;

  function hasDraft(pane) {
    const active = document.activeElement;
    if (!pane.contains(active)) return false;
    const title = active.closest("form[data-task-title]");
    if (title) return title.elements.title.value !== (title.dataset.saved ?? title.elements.title.value);
    if (active.matches("[data-editor]")) return active.textContent.trim() !== "";
    if (active.matches("textarea, input:not([type=hidden])")) return active.value !== active.defaultValue;
    return false;
  }

  function refreshPane() {
    const pane = document.querySelector("[data-task-pane]");
    // On All tasks (no data-doc-id) the pane may show a task from any list.
    if (!pane || (list.dataset.docId && pane.dataset.docId !== list.dataset.docId)) return;
    if (hasDraft(pane)) {
      stale = true;
      return;
    }
    stale = false;
    // Put the cursor back where it was (the reply box, say) once the pane is replaced.
    const active = document.activeElement;
    const where = !pane.contains(active) ? null : active.closest("[data-composer-form]") ? "[data-composer-form] [data-editor]" : active.id ? `#${active.id}` : null;
    htmx.ajax("GET", pane.dataset.paneUrl, { target: "#thread-pane", swap: "innerHTML" }).then(() => {
      if (where) document.querySelector(`[data-task-pane] ${where}`)?.focus();
    });
  }

  document.addEventListener("focusout", (event) => {
    if (stale && event.target.closest?.("[data-task-pane]")) setTimeout(refreshPane);
  }, { signal });

  // Your own change: the pane re-rendered itself if the change came from it; otherwise (a
  // checkbox or Claim in the list) it may be showing the task that changed.
  document.addEventListener("tether:tasks-changed", (event) => {
    refresh();
    // The pane updated itself if the change came from it, unless it was waiting for one.
    if (!event.target.closest?.("[data-task-pane]") || stale) setTimeout(refreshPane);
  }, { signal });
  document.addEventListener("tether:doc", (event) => {
    const { kind, id } = event.detail;
    if (kind !== "list" || (list.dataset.docId && id !== list.dataset.docId)) return;
    refresh();
    refreshPane();
  }, { signal });
  document.addEventListener("tether:reconnected", () => {
    refresh();
    refreshPane();
  }, { signal });

  // A task's title (a rich-text editor in the pane) saves on Enter, or when you leave it changed.
  document.addEventListener("focusin", (event) => {
    const form = event.target.closest?.("form[data-task-title]");
    if (form && form.dataset.saved === undefined) form.dataset.saved = form.elements.title.value;
  }, { signal });
  document.addEventListener("focusout", (event) => {
    const form = event.target.closest?.("form[data-task-title]");
    if (!form || form.contains(event.relatedTarget)) return;
    if (form.elements.title.value.trim() && form.elements.title.value !== form.dataset.saved) form.requestSubmit();
  }, { signal });

  // Deleting a task closes its pane (HX-Trigger: tether:close-pane).
  document.addEventListener("tether:close-pane", () => {
    document.getElementById("thread-pane")?.replaceChildren();
    const url = new URL(location.href);
    url.searchParams.delete("task");
    history.replaceState(history.state, "", url);
  }, { signal });

  // Claims count down: refresh now and then, so "12 minutes left" and expired leases stay true.
  const timer = setInterval(() => document.visibilityState === "visible" && refresh(), 60_000);
  signal.addEventListener("abort", () => clearInterval(timer));
});
