// Uploading files (chat/uploads.py). Two kinds of forms opt in with data-upload-url:
//
// - The composer (templates/cotton/composer.html, data-upload-conversation): files picked with
//   [data-attach], pasted or dropped upload at once and show as chips in [data-uploads]. Each
//   finished chip holds a hidden `upload` input, so the ids go with the message. Sending waits
//   for uploads in progress.
// - A canvas (chat/canvas.html, data-upload-canvas): the file goes into the document where the
//   caret was: an image inline, anything else as a link.
// Loaded after editor.js, which provides window.TetherEditor.

(() => {
  const headers = () => JSON.parse(document.body.getAttribute("hx-headers") || "{}");
  const escapeHtml = (text) => text.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);

  function formatSize(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function send(form, file, onProgress) {
    return new Promise((resolve, reject) => {
      const data = new FormData();
      data.append("file", file, file.name || "pasted-image.png");
      if (form.dataset.uploadConversation) data.append("conversation", form.dataset.uploadConversation);
      if (form.dataset.uploadCanvas) data.append("canvas", form.dataset.uploadCanvas);
      const xhr = new XMLHttpRequest();
      xhr.open("POST", form.dataset.uploadUrl);
      for (const [name, value] of Object.entries(headers())) xhr.setRequestHeader(name, value);
      xhr.upload.addEventListener("progress", (event) => event.lengthComputable && onProgress?.(event.loaded / event.total));
      xhr.addEventListener("load", () => {
        if (xhr.status >= 200 && xhr.status < 300) resolve(JSON.parse(xhr.responseText));
        else reject(new Error(xhr.status === 413 ? "Too big" : xhr.responseText.slice(0, 120) || "Upload failed"));
      });
      xhr.addEventListener("error", () => reject(new Error("Connection lost")));
      xhr.send(data);
    });
  }

  function tooBig(form, file) {
    const max = Number(form.dataset.uploadMax || 0);
    return max && file.size > max ? `Too big: files can be up to ${formatSize(max)}` : null;
  }

  // The composer --------------------------------------------------------------------------------

  const ICON =
    '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.5" class="size-6" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" d="m15.5 9.25-5.6 5.6a3.25 3.25 0 0 1-4.6-4.6l5.95-5.95a2.17 2.17 0 0 1 3.07 3.07L8.4 13.3a1.08 1.08 0 0 1-1.53-1.53l5.25-5.25"/></svg>';

  function chip(file) {
    const el = document.createElement("div");
    el.dataset.uploadChip = "";
    el.dataset.uploading = "";
    el.className = "group/chip relative flex h-14 max-w-64 items-center gap-2.5 rounded-lg border border-line bg-raised pr-3 pl-1";
    const preview = file.type.startsWith("image/") ? `<img src="${URL.createObjectURL(file)}" alt="" class="size-full object-cover">` : ICON;
    el.innerHTML = `
      <span class="flex size-12 shrink-0 items-center justify-center overflow-hidden rounded-md bg-hover text-muted">${preview}</span>
      <span class="min-w-0">
        <span class="block truncate text-[13px] font-bold text-fg-strong">${escapeHtml(file.name || "Pasted image")}</span>
        <span class="block truncate text-xs text-muted" data-chip-status>Uploading…</span>
      </span>
      <span class="absolute inset-x-1 bottom-1 h-0.5 overflow-hidden rounded-full bg-line" data-chip-bar><span class="block h-full w-0 bg-accent transition-[width]"></span></span>
      <button type="button" data-chip-remove aria-label="Remove ${escapeHtml(file.name || "file")}" title="Remove"
        class="absolute -top-2 -right-2 hidden size-5 items-center justify-center rounded-full bg-fg-strong text-app group-hover/chip:flex group-focus-within/chip:flex">
        <svg viewBox="0 0 20 20" fill="currentColor" class="size-3.5" aria-hidden="true"><path d="M6.28 5.22a.75.75 0 0 0-1.06 1.06L8.94 10l-3.72 3.72a.75.75 0 1 0 1.06 1.06L10 11.06l3.72 3.72a.75.75 0 1 0 1.06-1.06L11.06 10l3.72-3.72a.75.75 0 0 0-1.06-1.06L10 8.94 6.28 5.22Z"/></svg>
      </button>`;
    return el;
  }

  function refresh(form) {
    const editor = form.querySelector("[data-editor]");
    if (editor) window.TetherEditor.sync(editor, true);
  }

  async function attach(form, files) {
    const list = form.querySelector("[data-uploads]");
    for (const file of files) {
      if (list.children.length >= 10) {
        window.Tether.toast?.("Up to 10 files per message");
        break;
      }
      const el = chip(file);
      list.append(el);
      refresh(form);
      const status = el.querySelector("[data-chip-status]");
      const bar = el.querySelector("[data-chip-bar] span");
      const problem = tooBig(form, file);
      try {
        if (problem) throw new Error(problem);
        const upload = await send(form, file, (done) => (bar.style.width = `${Math.round(done * 100)}%`));
        if (!el.isConnected) {
          remove(form, upload.id);
          continue;
        }
        el.dataset.uploadId = upload.id;
        el.insertAdjacentHTML("beforeend", `<input type="hidden" name="upload" value="${upload.id}">`);
        status.textContent = formatSize(upload.size);
      } catch (error) {
        el.dataset.failed = "";
        status.textContent = error.message;
        status.classList.replace("text-muted", "text-danger");
      } finally {
        delete el.dataset.uploading;
        el.querySelector("[data-chip-bar]").remove();
      }
    }
  }

  function remove(form, id) {
    const url = form.dataset.uploadUrl.replace(/uploads\/$/, `uploads/${id}/delete/`);
    fetch(url, { method: "POST", headers: headers() });
  }

  document.addEventListener("click", (event) => {
    const button = event.target.closest?.("[data-attach]");
    if (button) {
      button.closest("form").querySelector("[data-attach-input]").click();
      return;
    }
    const removeButton = event.target.closest?.("[data-chip-remove]");
    if (removeButton) {
      const el = removeButton.closest("[data-upload-chip]");
      const form = el.closest("form");
      if (el.dataset.uploadId) remove(form, el.dataset.uploadId);
      el.remove();
      refresh(form);
      form.querySelector("[data-editor]")?.focus();
    }
  });

  document.addEventListener("change", (event) => {
    const input = event.target.closest?.("[data-attach-input]");
    if (!input || !input.files.length) return;
    const files = [...input.files];
    input.value = "";
    const form = input.closest("form");
    if (form.dataset.uploadCanvas) insertIntoCanvas(form, files);
    else attach(form, files);
  });

  // Sending waits for uploads still in progress; failed ones are just left out.
  document.addEventListener("htmx:beforeRequest", (event) => {
    const form = event.detail.elt;
    if (!form.matches?.("form[data-upload-url]") || !form.querySelector("[data-upload-chip][data-uploading]")) return;
    event.preventDefault();
    window.Tether.toast?.("Still uploading…");
  });

  // Canvases ------------------------------------------------------------------------------------

  // Where the caret last was in each canvas, since clicking the toolbar moves the focus away.
  const carets = new WeakMap();
  document.addEventListener("selectionchange", () => {
    const selection = getSelection();
    if (!selection.rangeCount) return;
    const node = selection.anchorNode;
    const editor = (node?.nodeType === 1 ? node : node?.parentElement)?.closest?.("[data-canvas-form] [data-editor]");
    if (editor) carets.set(editor, selection.getRangeAt(0).cloneRange());
  });

  function placeCaret(editor) {
    const selection = getSelection();
    let range = carets.get(editor);
    if (!range || !editor.contains(range.startContainer)) {
      range = document.createRange();
      range.selectNodeContents(editor);
      range.collapse(false);
    }
    editor.focus({ preventScroll: true });
    selection.removeAllRanges();
    selection.addRange(range);
  }

  async function insertIntoCanvas(form, files) {
    const editor = form.querySelector("[data-editor]");
    for (const file of files) {
      const problem = tooBig(form, file);
      if (problem) {
        window.Tether.toast?.(problem);
        continue;
      }
      window.Tether.toast?.(`Uploading ${file.name || "image"}…`);
      let upload;
      try {
        upload = await send(form, file);
      } catch (error) {
        window.Tether.toast?.(`Couldn't upload: ${error.message}`);
        continue;
      }
      let node;
      if (upload.is_image) {
        node = document.createElement("img");
        node.src = upload.url;
        node.alt = upload.name;
        node.dataset.uploadImage = "";
      } else {
        node = document.createElement("a");
        node.href = upload.url;
        node.textContent = `📎 ${upload.name}`;
      }
      placeCaret(editor);
      window.TetherEditor.insertNode(editor, node);
    }
  }

  // Pasting and dropping ------------------------------------------------------------------------

  const formFor = (target) =>
    target.closest?.("form[data-upload-url]") ?? target.closest?.("[data-drop-zone]")?.querySelector("form[data-upload-url]");

  document.addEventListener("paste", (event) => {
    const files = [...event.clipboardData.files];
    const form = files.length && formFor(event.target);
    if (!form) return;
    event.preventDefault();
    if (form.dataset.uploadCanvas) insertIntoCanvas(form, files);
    else attach(form, files);
  });

  const carriesFiles = (event) => event.dataTransfer?.types.includes("Files");
  let dragTarget = null;
  document.addEventListener("dragover", (event) => {
    const form = carriesFiles(event) && formFor(event.target);
    if (!form) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    if (dragTarget !== form) {
      dragTarget?.removeAttribute("data-dragging");
      dragTarget = form;
      form.setAttribute("data-dragging", "");
    }
  });
  const endDrag = () => {
    dragTarget?.removeAttribute("data-dragging");
    dragTarget = null;
  };
  document.addEventListener("dragleave", (event) => {
    if (!event.relatedTarget || !formFor(event.relatedTarget)) endDrag();
  });
  document.addEventListener("drop", (event) => {
    const form = carriesFiles(event) && formFor(event.target);
    endDrag();
    if (!form || !event.dataTransfer.files.length) return;
    event.preventDefault();
    const files = [...event.dataTransfer.files];
    if (form.dataset.uploadCanvas) {
      // Drop where the pointer is.
      const range = document.caretRangeFromPoint?.(event.clientX, event.clientY);
      const editor = form.querySelector("[data-editor]");
      if (range && editor.contains(range.startContainer)) carets.set(editor, range);
      insertIntoCanvas(form, files);
    } else {
      attach(form, files);
    }
  });
})();
