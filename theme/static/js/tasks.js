// To-do lists (chat/list.html, and All tasks: chat/todo.html, which has no data-doc-id and
// follows every list). The tasks (#tasks) are re-fetched, keeping the
// page's filters (its ?show= and ?label=), whenever they change: after your own action (the
// server's HX-Trigger: tether:tasks-changed) or someone else's (a `doc` live event for this
// list). An open task pane is re-fetched too, unless you're typing in it.

(() => {
  const list = document.querySelector("[data-task-list]");
  if (!list) return;

  function refresh() {
    const tasks = document.getElementById("tasks");
    if (tasks) htmx.ajax("GET", location.pathname + location.search, { target: tasks, swap: "outerHTML" });
  }

  function refreshPane() {
    const pane = document.querySelector("[data-task-pane]");
    // On All tasks (no data-doc-id) the pane may show a task from any list.
    if (!pane || (list.dataset.docId && pane.dataset.docId !== list.dataset.docId)) return;
    if (pane.contains(document.activeElement) && document.activeElement.matches("input, textarea, select")) return;
    htmx.ajax("GET", pane.dataset.paneUrl, { target: "#thread-pane", swap: "innerHTML" });
  }

  // Your own change: the pane re-rendered itself if the change came from it; otherwise (a
  // checkbox or Claim in the list) it may be showing the task that changed.
  document.addEventListener("tether:tasks-changed", (event) => {
    refresh();
    if (!event.target.closest?.("[data-task-pane]")) refreshPane();
  });
  document.addEventListener("tether:doc", (event) => {
    const { kind, id } = event.detail;
    if (kind !== "list" || (list.dataset.docId && id !== list.dataset.docId)) return;
    refresh();
    refreshPane();
  });
  document.addEventListener("tether:reconnected", () => {
    refresh();
    refreshPane();
  });

  // Deleting a task closes its pane (HX-Trigger: tether:close-pane).
  document.addEventListener("tether:close-pane", () => {
    document.getElementById("thread-pane")?.replaceChildren();
    const url = new URL(location.href);
    url.searchParams.delete("task");
    history.replaceState(history.state, "", url);
  });

  // Claims count down: refresh now and then, so "12 minutes left" and expired leases stay true.
  setInterval(() => document.visibilityState === "visible" && refresh(), 60_000);
})();
