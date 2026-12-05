// The drawing page (chat/drawing.html): mounts Excalidraw from the bundle built in
// frontend/excalidraw, saves the elements that changed, and merges other people's changes with
// Excalidraw's own reconcileElements. The server merges by element version too (chat/documents.py).
//
// The page has no toolbar of its own: Share sits in Excalidraw's top right, Copy link, Rename and
// Delete in its menu, and the title and save status next to the menu button ([data-drawing-title],
// hidden when the toolbar leaves no room; the tab and the menu's Rename still have it).
//
// The Library panel starts with the libraries in chat/static/chat/excalidraw-libraries
// (data-libraries) and keeps what you add, per browser (localStorage).

//
// Loaded with every workspace page (a small module: the bundle is only imported once a drawing
// is shown). Tether.mount starts it on a swapped-in drawing and unmounts Excalidraw when the page
// is left, saving what's unsaved first.

// Excalidraw's stylesheet and fonts, the first time a drawing opens.
function loadStylesheet(href) {
  let link = document.querySelector(`link[data-excalidraw-css]`);
  if (!link) {
    link = Object.assign(document.createElement("link"), { rel: "stylesheet", href });
    link.dataset.excalidrawCss = "";
    link.loaded = new Promise((resolve) => {
      link.onload = link.onerror = resolve;
    });
    document.head.append(link);
  }
  return link.loaded;
}

window.Tether.mount("[data-drawing]", (root, signal) => {
  start(root, signal).catch((error) => console.error(error));
});

async function start(root, signal) {
  window.EXCALIDRAW_ASSET_PATH = root.dataset.assets;
  const [lib] = await Promise.all([import(root.dataset.bundle), loadStylesheet(root.dataset.stylesheet)]);
  if (signal.aborted) return;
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
    if (!timer && !signal.aborted) timer = setTimeout(save, 400);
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

  // "Browse libraries" in the Library panel goes to libraries.excalidraw.com, whose "Add to
  // Excalidraw" comes back here with #addLibrary=<url of the .excalidrawlib>.
  async function fromLibrarySite() {
    const url = new URLSearchParams(location.hash.slice(1)).get("addLibrary");
    if (!url) return null;
    history.replaceState(history.state, "", location.pathname + location.search); // Keeps htmx's mark (Back).
    return new URL(url, location.href).origin === "https://libraries.excalidraw.com" ? url : null;
  }

  async function fetchLibrary(url) {
    const data = await (await fetch(url)).json();
    return lib.restoreLibraryItems(data.libraryItems ?? data.library ?? [], "published");
  }

  // The library, per browser: { items, sources: { <bundled file name or site URL>: [item ids] } }.
  // Bundled files (data-libraries) are added once each, so shapes you removed don't come back,
  // and a file no longer bundled takes its shapes with it. Your own shapes ("unpublished") stay.
  async function loadLibrary() {
    const { store } = window.Tether;
    let saved = store.get("excalidraw-library", { items: [], sources: {} });
    if (!saved.sources) saved = { items: saved.items.filter((item) => item.status !== "published"), sources: {} }; // The old format.
    const bundled = new Map((root.dataset.libraries || "").split(" ").filter(Boolean).map((url) => [url.split("/").pop(), url]));
    let { items, sources } = saved;
    for (const [name, ids] of Object.entries(sources)) {
      if (name.includes("/") || bundled.has(name)) continue;
      const gone = new Set(ids);
      items = items.filter((item) => !gone.has(item.id));
      delete sources[name];
    }
    const wanted = [...bundled].filter(([name]) => !sources[name]);
    const fromSite = await fromLibrarySite();
    if (fromSite) wanted.push([fromSite, fromSite]);
    for (const [name, url] of wanted) {
      try {
        const added = (await fetchLibrary(url)).filter((item) => !items.some((have) => have.id === item.id));
        items.push(...added);
        sources[name] = added.map((item) => item.id);
        if (name === fromSite) window.Tether.toast(`Added ${added.length} shapes to your library`);
      } catch {
        if (name === fromSite) window.Tether.toast("Couldn't add that library");
      }
    }
    store.set("excalidraw-library", { items, sources });
    return items;
  }
  const libraryItems = await loadLibrary();
  if (signal.aborted) return;
  const saveLibrary = (items) => {
    const { store } = window.Tether;
    store.set("excalidraw-library", { ...store.get("excalidraw-library", { sources: {} }), items });
  };

  const titleInput = document.querySelector("[data-doc-title]");
  const deleteForm = document.querySelector("[data-doc-delete]");
  const share = () => htmx.ajax("GET", root.dataset.shareUrl, { target: "#modal-root", swap: "innerHTML" });
  const menuItems = [
    { label: "Share…", onSelect: share },
    {
      label: "Copy link",
      onSelect: async () => {
        await navigator.clipboard.writeText(root.dataset.link).catch(() => {});
        window.Tether.toast("Copied");
      },
    },
  ];
  if (titleInput) {
    menuItems.push({
      label: "Rename…",
      onSelect: () => {
        const name = prompt("Rename the drawing", titleInput.value);
        if (name === null || !name.trim()) return;
        titleInput.value = name;
        titleInput.dispatchEvent(new Event("blur")); // documents.js saves the title on blur.
      },
    });
  }
  if (deleteForm) {
    menuItems.push(null, { label: "Delete drawing", danger: true, onSelect: () => confirm(deleteForm.dataset.confirm) && deleteForm.submit() });
  }

  root.querySelector("[data-drawing-loading]")?.remove();
  const editor = lib.mount(root, {
    initialData: { elements: scene.elements, scrollToContent: true, libraryItems },
    theme: theme(),
    viewModeEnabled: viewOnly,
    name: root.dataset.name,
    excalidrawAPI: (instance) => (api = instance),
    onChange: () => !viewOnly && schedule(),
    onLibraryChange: saveLibrary,
    libraryReturnUrl: location.origin + location.pathname,
    onShare: share,
    menuItems,
  });

  // Keep the title clear of Excalidraw's toolbar, or hide it when there's no room.
  const title = document.querySelector("[data-drawing-title]");
  function placeTitle() {
    const toolbar = root.querySelector(".App-menu_top .App-toolbar");
    const mobile = root.querySelector(".excalidraw--mobile");
    if (!title || !toolbar || mobile) return title && (title.hidden = true);
    title.hidden = false;
    const room = toolbar.getBoundingClientRect().left - title.getBoundingClientRect().left - 16;
    title.hidden = room < 120;
    title.style.width = `${Math.min(room, 360)}px`;
  }
  let placing = 0;
  const placeSoon = () => (placing ||= requestAnimationFrame(() => ((placing = 0), placeTitle())));
  const resized = new ResizeObserver(placeSoon);
  resized.observe(root);
  const changed = new MutationObserver(placeSoon);
  changed.observe(root, { childList: true, subtree: true });

  // Follow Tether's theme (Preferences, or the OS for "Sync with OS").
  const themed = new MutationObserver(() => editor.render({ theme: theme() }));
  themed.observe(document.documentElement, { attributes: true, attributeFilter: ["data-scheme"] });
  document.addEventListener(
    "tether:doc",
    (event) => {
      const { kind, id, version: theirs } = event.detail;
      if (kind === "drawing" && String(id) === root.dataset.docId && theirs > version) refresh();
    },
    { signal },
  );
  document.addEventListener("tether:reconnected", refresh, { signal });
  window.addEventListener("beforeunload", () => timer && save(), { signal });

  // Left for another page: save what's pending (save reads the scene before its first await),
  // then take Excalidraw down, with its own listeners on window and document.
  const stop = () => {
    if (timer) {
      clearTimeout(timer);
      save();
    }
    resized.disconnect();
    changed.disconnect();
    themed.disconnect();
    cancelAnimationFrame(placing);
    editor.unmount();
    api = null;
  };
  if (signal.aborted) stop();
  else signal.addEventListener("abort", stop);
}
