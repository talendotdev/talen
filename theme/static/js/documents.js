// Canvas and drawing pages (chat/canvas.html, chat/drawing.html): the title, autosaving a
// canvas, picking up other people's saves, and the "someone else changed this" banner.
// Drawings save themselves in drawing.js. See chat/documents.py for the server side.
// Loaded with every workspace page; each part starts when its page is swapped in (Tether.mount)
// and stops when it's left, saving what's unsaved.

window.TetherDocuments = (() => {
  // The CSRF token and client id that htmx sends (set on <body> in chat/shell.html).
  const headers = () => JSON.parse(document.body.getAttribute("hx-headers") || "{}");

  async function post(url, data) {
    const body = data instanceof FormData ? data : JSON.stringify(data);
    const extra = data instanceof FormData ? {} : { "Content-Type": "application/json" };
    return fetch(url, { method: "POST", body, headers: { ...headers(), ...extra } });
  }

  function setStatus(text) {
    const status = document.querySelector("[data-doc-status]");
    if (status) status.textContent = text;
  }

  // The title saves when it loses focus or on Enter (leaving the page counts).
  window.Tether.mount("[data-doc-title]", (title) => {
    let saved = title.value;
    const save = async () => {
      if (title.value.trim() === saved) return;
      const form = new FormData();
      form.set("title", title.value);
      const response = await post(title.dataset.renameUrl, form);
      if (!response.ok) return;
      title.value = saved = (await response.json()).title;
      document.dispatchEvent(new CustomEvent("tether:tabs-changed")); // Its tab shows the title.
    };
    title.addEventListener("blur", save);
    title.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        title.blur();
      }
    });
    return save; // Left the page while editing it (no blur then).
  });

  // Canvases ------------------------------------------------------------------------------------

  window.Tether.mount("[data-canvas]", (root, signal) => {
    const editor = root.querySelector("[data-editor]");
    if (!editor) return;
    const title = document.querySelector("[data-doc-title]");
    const form = editor.closest("form");
    const body = form.querySelector("input[name=body]");
    let version = Number(root.dataset.version);
    // Adopt the content now (editor.js would on htmx:load) so `body` holds the editor's own
    // Markdown for it, and that's the baseline: opening a canvas mustn't count as an edit.
    window.TetherEditor.init(editor);
    let lastSaved = body.value;
    let timer = null;
    let saving = null;
    let conflict = null; // Their state, while the banner is up.

    const banner = document.querySelector("[data-doc-conflict]");

    async function save(force = false) {
      clearTimeout(timer);
      if (saving) return saving.then(() => save(force));
      const markdown = body.value;
      if (markdown === lastSaved && !force) return;
      const data = new FormData();
      data.set("body", markdown);
      data.set("version", String(version));
      if (force) data.set("force", "1");
      setStatus("Saving…");
      saving = post(root.dataset.saveUrl, data)
        .then(async (response) => {
          if (response.status === 409) {
            showConflict(await response.json());
            return;
          }
          if (!response.ok) {
            setStatus("Couldn't save. Retrying…");
            timer = setTimeout(save, 3000);
            return;
          }
          version = (await response.json()).version;
          lastSaved = markdown;
          setStatus(body.value === markdown ? "Saved" : "Saving…");
          if (body.value !== markdown) timer = setTimeout(save, 600);
        })
        .catch(() => {
          setStatus("Offline. Will save when you're back.");
          timer = setTimeout(save, 3000);
        })
        .finally(() => (saving = null));
      return saving;
    }

    function showConflict(theirs) {
      conflict = theirs;
      version = theirs.version;
      banner.querySelector("[data-doc-conflict-by]").textContent = theirs.by || "Someone";
      banner.hidden = false;
      setStatus("Not saved");
    }

    function replaceContent(state) {
      editor.innerHTML = state.html;
      delete editor.dataset.ready;
      body.value = state.body;
      window.TetherEditor.init(editor); // Adopts checklists and mentions, and normalizes `body`.
      lastSaved = body.value;
      version = state.version;
      if (title && document.activeElement !== title && state.title) title.value = state.title;
    }

    editor.addEventListener("tether:change", () => {
      if (conflict) return; // Wait for a choice.
      setStatus("Editing…");
      clearTimeout(timer);
      timer = setTimeout(save, 800);
    });
    window.addEventListener(
      "beforeunload",
      (event) => {
        if (body.value !== lastSaved) {
          save();
          event.preventDefault();
        }
      },
      { signal },
    );
    // Left for another page of the workspace: save what's unsaved, without asking.
    signal.addEventListener("abort", () => {
      clearTimeout(timer);
      if (body.value !== lastSaved && !conflict) save();
    });

    banner?.querySelector("[data-doc-take-theirs]").addEventListener("click", () => {
      replaceContent(conflict);
      conflict = null;
      banner.hidden = true;
      setStatus("Up to date");
    });
    banner?.querySelector("[data-doc-keep-mine]").addEventListener("click", () => {
      conflict = null;
      banner.hidden = true;
      save(true);
    });

    // Someone else saved: take their version if there's nothing unsaved here, otherwise ask.
    async function refresh(by) {
      const response = await fetch(root.dataset.contentUrl);
      if (!response.ok) return;
      const state = await response.json();
      if (state.version <= version) return;
      if (body.value === lastSaved && !saving) {
        const focused = editor.contains(document.activeElement);
        replaceContent(state);
        if (focused) editor.focus();
        setStatus(`Edited by ${by || state.by} just now`);
      } else {
        showConflict(state);
      }
    }
    document.addEventListener(
      "tether:doc",
      (event) => {
        const { kind, id, version: theirs, by } = event.detail;
        if (kind === "canvas" && String(id) === root.dataset.docId && theirs > version) refresh(by);
      },
      { signal },
    );
    document.addEventListener("tether:reconnected", () => refresh(), { signal });
  });

  return { post, setStatus };
})();

// Images in a canvas (uploaded ones, chat/uploads.py). Right-click for Open, Download, Copy link
// and, when you can edit, Delete. Clicking one in the editor selects it, so Delete or Backspace
// removes it as well. Removing an image changes the body, which autosaves like any edit. The
// file stays stored: undo can bring the image back.
(() => {
  const IMAGE = ".canvas-body img[data-upload-image]";

  function select(img) {
    const range = document.createRange();
    range.selectNode(img);
    getSelection().removeAllRanges();
    getSelection().addRange(range);
    img.dataset.selected = ""; // Outlined (styles.css) until the selection moves on.
  }

  document.addEventListener("selectionchange", () => {
    const selection = getSelection();
    for (const img of document.querySelectorAll("[data-editor] img[data-selected]")) {
      if (!selection.rangeCount || !selection.containsNode(img)) delete img.dataset.selected;
    }
  });

  function remove(img) {
    const editor = img.closest("[data-editor]");
    if (!editor) return;
    editor.focus({ preventScroll: true });
    select(img);
    document.execCommand("delete"); // Through the editor's history, so Ctrl+Z brings it back.
    if (img.isConnected) img.remove();
    window.TetherEditor.sync(editor);
  }

  document.addEventListener(
    "contextmenu",
    (event) => {
      const img = event.target.closest?.(IMAGE);
      if (!img) return;
      event.preventDefault();
      const url = new URL(img.getAttribute("src"), location.href);
      const download = new URL(url);
      download.searchParams.set("download", "1");
      const items = [
        { label: "Open image", onSelect: () => window.open(url, "_blank", "noopener") },
        { label: "Download", onSelect: () => (location.href = download) },
        {
          label: "Copy link",
          onSelect: async () => {
            await navigator.clipboard.writeText(url.href).catch(() => {});
            window.Tether.toast("Copied");
          },
        },
      ];
      if (img.closest("[data-editor]")) items.push(null, { label: "Delete image", danger: true, onSelect: () => remove(img) });
      window.Tether.contextMenu.show(items, event.clientX, event.clientY);
    },
    true, // Before tether.js's own right-click handler, which then leaves it alone.
  );

  document.addEventListener("click", (event) => {
    const img = event.target.closest?.(`[data-editor] ${IMAGE.replace(".canvas-body ", "")}`);
    if (img) select(img);
  });
})();
