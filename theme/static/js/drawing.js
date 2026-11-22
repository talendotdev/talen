// The drawing page (chat/drawing.html): mounts Excalidraw from the bundle built in
// frontend/excalidraw, saves the elements that changed, and merges other people's changes with
// Excalidraw's own reconcileElements. The server merges by element version too (chat/documents.py).

const root = document.querySelector("[data-drawing]");
if (root) {
  const lib = await import(root.dataset.bundle);
  const { post, setStatus } = window.TetherDocuments;
  const scene = JSON.parse(document.getElementById("drawing-scene").textContent);
  const viewOnly = root.hasAttribute("data-view-only");
  let version = scene.version;
  let api = null;
  // What the server has of each element (by version), so a save only sends what changed.
  const sent = new Map(scene.elements.map((e) => [e.id, e.version]));
  let timer = null;
  let saving = false;
  let previewDue = 0;

  const theme = () => (document.documentElement.dataset.scheme === "dark" ? "dark" : "light");

  async function preview(elements) {
    try {
      const svg = await lib.exportToSvg({
        elements: elements.filter((e) => !e.isDeleted),
        appState: { exportBackground: true, viewBackgroundColor: "#ffffff", exportWithDarkMode: false },
        files: null,
      });
      return svg.outerHTML;
    } catch {
      return null;
    }
  }

  async function save() {
    timer = null;
    if (!api || saving) return schedule();
    const elements = api.getSceneElementsIncludingDeleted();
    const changed = elements.filter((e) => (sent.get(e.id) ?? -1) < e.version);
    if (!changed.length) return;
    saving = true;
    setStatus("Saving…");
    const payload = { elements: changed };
    // A fresh preview at most every 5 seconds: it's for cards and the Drawings tab.
    if (Date.now() > previewDue) {
      payload.preview = await preview(elements);
      previewDue = Date.now() + 5000;
    }
    try {
      const response = await post(root.dataset.sceneUrl, payload);
      if (!response.ok) throw new Error(String(response.status));
      version = Math.max(version, (await response.json()).version);
      for (const e of changed) sent.set(e.id, Math.max(sent.get(e.id) ?? -1, e.version));
      setStatus("Saved");
    } catch {
      setStatus("Couldn't save. Retrying…");
      setTimeout(schedule, 3000);
    } finally {
      saving = false;
    }
  }

  function schedule() {
    if (!timer) timer = setTimeout(save, 400);
  }

  // Someone else saved: fetch the scene and merge it into ours.
  async function refresh() {
    const response = await fetch(root.dataset.sceneUrl);
    if (!response.ok || !api) return;
    const remote = await response.json();
    if (remote.version <= version) return;
    const merged = lib.reconcileElements(api.getSceneElementsIncludingDeleted(), lib.restoreElements(remote.elements, null), api.getAppState());
    for (const e of remote.elements) sent.set(e.id, Math.max(sent.get(e.id) ?? -1, e.version));
    api.updateScene({ elements: merged, captureUpdate: lib.CaptureUpdateAction.NEVER });
    version = remote.version;
  }

  root.querySelector("[data-drawing-loading]")?.remove();
  const editor = lib.mount(root, {
    initialData: { elements: scene.elements, scrollToContent: true },
    theme: theme(),
    viewModeEnabled: viewOnly,
    name: root.dataset.name,
    excalidrawAPI: (instance) => (api = instance),
    onChange: () => !viewOnly && schedule(),
  });

  // Follow Tether's theme (Preferences, or the OS for "Sync with OS").
  new MutationObserver(() => editor.render({ theme: theme() })).observe(document.documentElement, {
    attributes: true,
    attributeFilter: ["data-scheme"],
  });
  document.addEventListener("tether:doc", (event) => {
    const { kind, id, version: theirs } = event.detail;
    if (kind === "drawing" && String(id) === root.dataset.docId && theirs > version) refresh();
  });
  document.addEventListener("tether:reconnected", refresh);
  window.addEventListener("beforeunload", () => timer && save());
}
