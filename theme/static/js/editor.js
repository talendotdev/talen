// The WYSIWYG message editor: any [data-editor] contenteditable inside a form (the composer,
// the inline message edit). Formatting shows as you type, but what's sent is Markdown, kept in
// the form's hidden `body` input on every change (chat/markdown.py renders it back).
//
// - Toolbar buttons ([data-format]) and Slack's shortcuts apply formatting with execCommand,
//   so the browser's undo works.
// - Typing Markdown converts in place: **bold**, *italic* or _italic_, ~strike~, `code`, and
//   at the start of a line "- ", "1. ", "> " and ```.
// - ":" plus two letters suggests emoji, and a complete :shortcode: becomes the emoji. "@"
//   suggests people (and @channel, @here in channels). Mentions are chips serialized as <@id>.
//   "#" suggests channels (data-channels-url); they're chips serialized as <#C…> (chat/markdown.py).
// - Enter sends, Shift+Enter adds a line (a new item in a list). Inside a code block, Enter
//   adds a line; Enter on an empty last line leaves the block.
// - data-mode="document" (canvases, chat/canvas.html): Enter starts a new paragraph instead of
//   sending, and there are headings ("# ", "## ") and checklists ("[] "). Every change fires a
//   bubbling `tether:change` event (documents.js autosaves on it).
// - The Markdown goes in the form's hidden input named by data-input ("body" by default).
// Loaded after tether.js, which provides window.Tether.

(() => {
  const { store, modKey } = window.Tether;
  const ZWSP = "​";
  const escapeHtml = (text) => text.replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);

  // Markdown serializer ------------------------------------------------------------------------

  const BLOCKS = new Set(["P", "DIV", "UL", "OL", "LI", "BLOCKQUOTE", "PRE", "H1", "H2", "H3", "H4", "H5", "H6", "TABLE", "HR"]);

  // Escape characters that would otherwise become formatting. Underscores only matter at word
  // edges (snake_case and URLs stay readable), and a single ~ isn't strikethrough.
  function escapeText(text) {
    return text
      .replace(/[ ]/g, " ")
      .replaceAll(ZWSP, "")
      .replace(/[\\`*[\]<]/g, "\\$&")
      .replace(/~~/g, "\\~\\~")
      .replace(/(^|[^\p{L}\p{N}])_|_(?=$|[^\p{L}\p{N}])/gu, (m) => m.replace("_", "\\_"));
  }

  // Lines that would start a list, quote, heading or rule if they weren't escaped.
  function escapeLineStarts(text) {
    return text
      .split("\n")
      .map((line) =>
        line
          .replace(/^(\s*)([#>+-])(?=\s|$)/, "$1\\$2")
          .replace(/^(\s*)(\d+)([.)])(?=\s|$)/, "$1$2\\$3")
          .replace(/^(\s*)([=-]{2,})\s*$/, "$1\\$2"),
      )
      .join("\n");
  }

  // Wrap in a Markdown marker, keeping surrounding spaces outside it (`** x**` isn't bold) and
  // wrapping each line separately (emphasis can't span lines).
  function wrap(text, mark) {
    return text
      .split("\n")
      .map((line) => {
        if (!line.trim()) return line;
        const lead = line.match(/^\s*/)[0];
        const trail = line.match(/\s*$/)[0];
        return `${lead}${mark}${line.trim()}${mark}${trail}`;
      })
      .join("\n");
  }

  function codeSpan(text) {
    text = text.replaceAll(ZWSP, "").replace(/ /g, " ");
    if (!text) return "";
    const fence = text.includes("`") ? "``" : "`";
    const pad = text.startsWith("`") || text.endsWith("`") ? " " : "";
    return `${fence}${pad}${text}${pad}${fence}`;
  }

  function inline(node) {
    if (node.nodeType === Node.TEXT_NODE) return escapeText(node.data);
    if (node.nodeType !== Node.ELEMENT_NODE) return "";
    if (node.classList.contains("mention")) {
      if (node.dataset.channel) return `<#${node.dataset.channel}>`;
      const id = node.dataset.mention;
      return /^\d+$/.test(id) ? `<@${id}>` : id ? `<!${id}>` : node.textContent;
    }
    const inner = () => [...node.childNodes].map(inline).join("");
    switch (node.tagName) {
      case "BR":
        return "\n";
      case "B":
      case "STRONG":
        return wrap(inner(), "**");
      case "I":
      case "EM":
        return wrap(inner(), "*");
      case "S":
      case "STRIKE":
      case "DEL":
        return wrap(inner(), "~~");
      case "CODE":
        return codeSpan(node.textContent);
      case "IMG": {
        // Only uploads render as images (chat/markdown.py); anything else would just be lost.
        const src = node.getAttribute("src") || "";
        const alt = (node.getAttribute("alt") || "").replace(/[[\]\\]/g, "\\$&");
        return /^\/w\/[a-z0-9-]+\/uploads\//.test(src) ? `![${alt}](${src.replace(/[()\s]/g, encodeURIComponent)})` : "";
      }
      case "A": {
        const href = node.getAttribute("href") || "";
        const text = inner();
        // Relative links are uploads (uploads.js) and other Tether pages.
        if (!href || !/^(https?:|mailto:|\/(?!\/))/i.test(href)) return text;
        if (node.textContent.trim() === href) return href;
        return `[${text}](${href.replace(/[()\s]/g, encodeURIComponent)})`;
      }
      case "SPAN":
        // An "(edited)" label never belongs in the body.
        return node.matches("[data-edited]") ? "" : inner();
      default:
        return BLOCKS.has(node.tagName) ? block(node) : inner();
    }
  }

  const inlines = (nodes) => escapeLineStarts([...nodes].map(inline).join(""));

  function list(node, depth = 0) {
    const start = Number(node.getAttribute("start") || 1);
    return [...node.children]
      .filter((li) => li.tagName === "LI")
      .map((li, i) => {
        const checklist = node.matches("[data-checklist]");
        const marker = node.tagName === "OL" ? `${start + i}. ` : checklist ? (li.dataset.checked === "true" ? "- [x] " : "- [ ] ") : "- ";
        const indent = " ".repeat(checklist ? 2 : marker.length);
        const own = [...li.childNodes].filter((c) => !(c.nodeType === 1 && (c.tagName === "UL" || c.tagName === "OL")));
        const nested = [...li.children].filter((c) => c.tagName === "UL" || c.tagName === "OL");
        const text = own
          .map((c) => (c.nodeType === 1 && c.tagName === "P" ? inlines(c.childNodes) : inlines([c])))
          .join("")
          .replace(/\n+$/, "");
        const lines = text.split("\n").map((line, j) => (j === 0 ? marker + line : indent + line));
        for (const sub of nested) lines.push(...list(sub, depth + 1).split("\n").map((line) => indent + line));
        return lines.join("\n");
      })
      .join("\n");
  }

  function table(node) {
    const rows = [...node.querySelectorAll("tr")].map((tr) => [...tr.children].map((cell) => inlines(cell.childNodes).replace(/\|/g, "\\|")));
    if (!rows.length) return "";
    const line = (cells) => `| ${cells.join(" | ")} |`;
    return [line(rows[0]), line(rows[0].map(() => "---")), ...rows.slice(1).map(line)].join("\n");
  }

  // A code block's text: line breaks may be "\n" or <br>, depending on how they were typed.
  function preText(node) {
    let text = "";
    for (const child of node.childNodes) {
      if (child.nodeType === Node.TEXT_NODE) text += child.data;
      else if (child.nodeName === "BR") text += "\n";
      else text += preText(child);
    }
    return text.replaceAll(ZWSP, "").replace(/\u00a0/g, " ");
  }

  function block(node) {
    const tag = node.tagName;
    if (tag === "UL" || tag === "OL") return list(node);
    if (tag === "PRE") return "```\n" + preText(node).replace(/\n$/, "") + "\n```";
    if (tag === "BLOCKQUOTE") return blocks(node).split("\n").map((line) => (line ? `> ${line}` : ">")).join("\n");
    if (tag === "HR") return "---";
    if (tag === "TABLE") return table(node);
    if (/^H[1-6]$/.test(tag)) return `${"#".repeat(Number(tag[1]))} ${inlines(node.childNodes)}`;
    if ([...node.children].some((c) => BLOCKS.has(c.tagName))) return blocks(node);
    return inlines(node.childNodes);
  }

  // Block children become paragraphs separated by blank lines; runs of inline nodes between
  // them form a paragraph of their own.
  function blocks(parent) {
    const out = [];
    let run = [];
    const flush = () => {
      if (run.length) out.push(inlines(run));
      run = [];
    };
    for (const node of parent.childNodes) {
      if (node.nodeType === 1 && BLOCKS.has(node.tagName)) {
        flush();
        out.push(block(node));
      } else {
        run.push(node);
      }
    }
    flush();
    return out
      .map((b) => b.replace(/\n+$/, ""))
      .filter((b) => b.trim())
      .join("\n\n");
  }

  const toMarkdown = (editor) => blocks(editor).replace(/[ \t]+$/gm, "").trim();

  // Editor state -------------------------------------------------------------------------------

  const formOf = (editor) => editor.closest("form");
  const editorOf = (node) => (node?.nodeType === 1 ? node : node?.parentElement)?.closest?.("[data-editor]");

  function isEmpty(editor) {
    return !editor.textContent.replaceAll(ZWSP, "").trim() && !editor.querySelector(".mention, li, pre, blockquote, img");
  }

  // Files attached in the composer (uploads.js) are something to send, even with no text.
  const hasAttachments = (form) => !!form?.querySelector("[data-upload-chip]");

  // Keep the hidden `body` input, the send button's state (data-empty) and the placeholder
  // (which needs a truly empty element) in step with the content.
  function sync(editor, silent = false) {
    if (isEmpty(editor) && editor.innerHTML !== "" && editor.dataset.mode !== "document") editor.innerHTML = "";
    const form = formOf(editor);
    const body = form.querySelector(`input[name=${editor.dataset.input || "body"}]`);
    const markdown = toMarkdown(editor);
    if (body && body.value !== markdown) {
      body.value = markdown;
      if (!silent) editor.dispatchEvent(new CustomEvent("tether:change", { bubbles: true, detail: { markdown } }));
    }
    form.toggleAttribute("data-empty", isEmpty(editor) && !hasAttachments(form));
  }

  function clear(editor) {
    editor.innerHTML = "";
    sync(editor);
  }

  function init(editor) {
    if (editor.dataset.ready) return;
    editor.dataset.ready = "true";
    for (const mention of editor.querySelectorAll(".mention")) {
      mention.contentEditable = "false";
      mention.removeAttribute("data-profile-card");
    }
    editor.querySelector("[data-edited]")?.remove();
    adoptChecklists(editor);
    sync(editor, true); // Loading content isn't a change.
    if (editor.hasAttribute("data-autofocus")) focusEnd(editor);
  }

  // Rendered Markdown checklists have disabled checkboxes (chat/markdown.py); the editor keeps
  // the state on the item instead (data-checked) and draws the box in CSS.
  function adoptChecklists(root) {
    for (const list of root.querySelectorAll("ul.contains-task-list")) {
      list.classList.remove("contains-task-list");
      list.dataset.checklist = "";
    }
    for (const item of root.querySelectorAll("li.task-list-item")) {
      const box = item.querySelector(":scope > input[type=checkbox], :scope > p > input[type=checkbox]");
      item.dataset.checked = String(!!box?.checked);
      box?.remove();
      item.classList.remove("task-list-item");
      const first = item.firstChild;
      if (first?.nodeType === Node.TEXT_NODE) first.data = first.data.replace(/^\s+/, "");
    }
  }

  function focusEnd(editor) {
    editor.focus();
    const range = document.createRange();
    range.selectNodeContents(editor);
    range.collapse(false);
    const selection = getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }

  htmx.onLoad((root) => {
    const editors = root.matches?.("[data-editor]") ? [root] : root.querySelectorAll?.("[data-editor]") ?? [];
    for (const editor of editors) init(editor);
    for (const form of root.querySelectorAll?.("form[data-composer-form]") ?? []) syncFormatBar(form);
  });

  document.execCommand("defaultParagraphSeparator", false, "p");

  // The last selection inside each editor, so the emoji picker and link form (which take focus)
  // can insert where the caret was.
  const savedRanges = new WeakMap();
  document.addEventListener("selectionchange", () => {
    const selection = getSelection();
    if (!selection.rangeCount) return;
    const editor = editorOf(selection.anchorNode);
    if (editor) {
      savedRanges.set(editor, selection.getRangeAt(0).cloneRange());
      syncFormatBar(formOf(editor));
      syncButtons(editor);
    }
  });

  function restoreSelection(editor) {
    editor.focus();
    const range = savedRanges.get(editor);
    if (range && editor.contains(range.startContainer)) {
      const selection = getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
    } else {
      focusEnd(editor);
    }
  }

  function insertText(editor, text) {
    restoreSelection(editor);
    document.execCommand("insertText", false, text);
    sync(editor);
  }

  // Insert a node at the caret without execCommand: Chrome's insertHTML moves a
  // contenteditable=false chip (a mention) out of the paragraph it belongs in.
  function insertNode(editor, node) {
    const selection = getSelection();
    const range = selection.getRangeAt(0);
    range.deleteContents();
    const space = document.createTextNode("\u00a0");
    range.insertNode(space);
    range.insertNode(node);
    range.setStartAfter(space);
    range.collapse(true);
    selection.removeAllRanges();
    selection.addRange(range);
    sync(editor);
  }

  // Documents always type into a block, so headings and lists have something to apply to:
  // text typed straight into the editor (an empty canvas) is wrapped in a <p> first.
  function ensureBlock(editor) {
    const selection = getSelection();
    if (!selection.rangeCount) return;
    const { anchorNode: node, anchorOffset: offset } = selection;
    let target = null;
    if (node === editor && ![...editor.childNodes].some((c) => BLOCKS.has(c.nodeName))) {
      const p = document.createElement("p");
      while (editor.firstChild) p.append(editor.firstChild);
      if (!p.childNodes.length) p.append(document.createElement("br"));
      editor.append(p);
      target = [p, 0];
    } else if (node?.parentNode === editor && node.nodeType === Node.TEXT_NODE) {
      const p = document.createElement("p");
      editor.insertBefore(p, node);
      while (p.nextSibling && p.nextSibling.nodeName !== "BR" && !BLOCKS.has(p.nextSibling.nodeName)) p.append(p.nextSibling);
      target = [node, offset];
    }
    if (target) {
      const range = document.createRange();
      range.setStart(...target);
      range.collapse(true);
      selection.removeAllRanges();
      selection.addRange(range);
    }
  }
  document.addEventListener("beforeinput", (event) => {
    const editor = event.target.closest?.("[data-editor][data-mode=document]");
    if (editor) ensureBlock(editor);
  });

  function insertHtml(editor, html) {
    document.execCommand("insertHTML", false, html);
    for (const mention of editor.querySelectorAll(".mention")) mention.contentEditable = "false";
    sync(editor);
  }

  // Formatting ---------------------------------------------------------------------------------

  const closestIn = (editor, selector) => {
    const node = getSelection().anchorNode;
    const element = (node?.nodeType === 1 ? node : node?.parentElement)?.closest(selector);
    return element && editor.contains(element) ? element : null;
  };

  function unwrap(element) {
    const parent = element.parentNode;
    while (element.firstChild) parent.insertBefore(element.firstChild, element);
    element.remove();
  }

  function applyFormat(editor, name) {
    restoreSelection(editor);
    const selection = getSelection();
    const text = selection.toString();
    switch (name) {
      case "bold":
      case "italic":
        document.execCommand(name);
        break;
      case "strike":
        document.execCommand("strikeThrough");
        break;
      case "ordered":
        document.execCommand("insertOrderedList");
        break;
      case "bullet":
        document.execCommand("insertUnorderedList");
        break;
      case "quote": {
        const quote = closestIn(editor, "blockquote");
        if (quote) unwrap(quote);
        else document.execCommand("formatBlock", false, "blockquote");
        break;
      }
      case "code": {
        const code = closestIn(editor, "code");
        if (code) unwrap(code);
        else insertHtml(editor, `<code>${escapeHtml(text) || ZWSP}</code>${ZWSP}`);
        break;
      }
      case "codeblock": {
        const pre = closestIn(editor, "pre");
        if (pre) {
          const p = document.createElement("p");
          p.innerHTML = escapeHtml(preText(pre).replace(/\n$/, "")).replace(/\n/g, "<br>") || "<br>";
          pre.replaceWith(p);
        } else {
          insertHtml(editor, `<pre>${escapeHtml(text) || "<br>"}</pre>`);
        }
        break;
      }
      case "h1":
      case "h2":
      case "h3": {
        const tag = name.toUpperCase();
        document.execCommand("formatBlock", false, closestIn(editor, tag) ? "p" : tag);
        break;
      }
      case "checklist": {
        const current = closestIn(editor, "ul[data-checklist]");
        if (current) {
          document.execCommand("insertUnorderedList"); // Back to paragraphs.
        } else {
          if (!closestIn(editor, "ul")) document.execCommand("insertUnorderedList");
          const list = closestIn(editor, "ul");
          if (list) {
            list.dataset.checklist = "";
            for (const item of list.children) item.dataset.checked ??= "false";
          }
        }
        break;
      }
      case "link":
        openLinkForm(editor);
        return;
    }
    sync(editor);
    syncButtons(editor);
  }

  // Toolbar buttons show whether the selection already has their format.
  function syncButtons(editor) {
    const form = formOf(editor);
    const state = {
      bold: document.queryCommandState("bold"),
      italic: document.queryCommandState("italic"),
      strike: document.queryCommandState("strikeThrough"),
      ordered: !!closestIn(editor, "ol"),
      bullet: !!closestIn(editor, "ul:not([data-checklist])"),
      checklist: !!closestIn(editor, "ul[data-checklist]"),
      h1: !!closestIn(editor, "h1"),
      h2: !!closestIn(editor, "h2"),
      quote: !!closestIn(editor, "blockquote"),
      code: !!closestIn(editor, "code"),
      codeblock: !!closestIn(editor, "pre"),
      link: !!closestIn(editor, "a"),
    };
    for (const button of form.querySelectorAll("[data-format]")) {
      button.setAttribute("aria-pressed", String(!!state[button.dataset.format]));
    }
  }

  // A small form above the composer for the link's URL (Slack's link dialog).
  function openLinkForm(editor) {
    const form = formOf(editor);
    form.querySelector("[data-link-form]")?.remove();
    const existing = closestIn(editor, "a");
    const box = document.createElement("div");
    box.dataset.linkForm = "";
    box.className = "absolute bottom-full left-2 z-30 mb-1 flex w-80 max-w-[calc(100%-1rem)] items-center gap-2 rounded-lg border border-line bg-raised p-2 shadow-xl";
    box.innerHTML = `<input type="url" placeholder="Paste a link" aria-label="Link" class="h-8 min-w-0 flex-1 rounded-md border border-line-strong bg-input px-2 text-[15px] text-fg-strong focus:border-focus focus:outline-none">
      <button type="button" class="h-8 rounded-md bg-accent px-3 text-[13px] font-bold text-accent-fg hover:bg-accent-hover">Save</button>`;
    form.append(box);
    const input = box.querySelector("input");
    input.value = existing?.getAttribute("href") ?? "https://";
    input.focus();
    input.select();
    const save = () => {
      let url = input.value.trim();
      box.remove();
      restoreSelection(editor);
      if (url && url !== "https://") {
        if (!/^(https?:|mailto:)/i.test(url)) url = `https://${url}`;
        if (existing) existing.setAttribute("href", url);
        else if (getSelection().isCollapsed) insertHtml(editor, `<a href="${escapeHtml(url)}">${escapeHtml(url)}</a>${ZWSP}`);
        else document.execCommand("createLink", false, url);
      } else if (existing && !url) {
        unwrap(existing);
      }
      sync(editor);
    };
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        save();
      } else if (event.key === "Escape") {
        event.preventDefault();
        box.remove();
        restoreSelection(editor);
      }
    });
    box.querySelector("button").addEventListener("click", save);
  }

  // Slack's shortcuts. `code` is the physical key, so Shift doesn't change it.
  const SHORTCUTS = [
    { code: "KeyB", format: "bold" },
    { code: "KeyI", format: "italic" },
    { code: "KeyU", block: true }, // Underline: Markdown has none.
    { code: "KeyX", shift: true, format: "strike" },
    { code: "KeyC", shift: true, format: "code" },
    { code: "KeyC", shift: true, alt: true, format: "codeblock" },
    { code: "KeyU", shift: true, format: "link" },
    { code: "Digit7", shift: true, format: "ordered" },
    { code: "Digit8", shift: true, format: "bullet" },
    { code: "Digit9", shift: true, format: "quote" },
  ];

  // The formatting bar: pinned open with "Aa" (remembered), or floating above the composer while
  // text is selected. Its state is data-format-bar on the form: on, off or float.
  function syncFormatBar(form) {
    if (!form?.hasAttribute("data-composer-form")) return;
    const pinned = store.get("format-bar", false);
    const editor = form.querySelector("[data-editor]");
    const selection = getSelection();
    const selecting = !selection.isCollapsed && editor.contains(selection.anchorNode) && editor.contains(document.activeElement);
    form.dataset.formatBar = pinned ? "on" : selecting ? "float" : "off";
    const toggle = form.querySelector("[data-toggle-format]");
    if (!toggle) return;
    toggle.setAttribute("aria-pressed", String(pinned));
    toggle.setAttribute("aria-label", pinned ? "Hide formatting" : "Show formatting");
    toggle.title = toggle.getAttribute("aria-label");
  }

  document.addEventListener("mousedown", (event) => {
    // Keep the editor's focus and selection when clicking the toolbar or a suggestion.
    if (event.target.closest?.("[data-format], [data-toggle-format], #suggest")) event.preventDefault();
  });

  document.addEventListener("click", (event) => {
    const button = event.target.closest?.("[data-format]");
    if (button) {
      applyFormat(button.closest("form").querySelector("[data-editor]"), button.dataset.format);
      return;
    }
    const toggle = event.target.closest?.("[data-toggle-format]");
    if (toggle) {
      store.set("format-bar", !store.get("format-bar", false));
      for (const form of document.querySelectorAll("form[data-composer-form]")) syncFormatBar(form);
      toggle.closest("form").querySelector("[data-editor]").focus();
    }
  });

  // Markdown typed in place ---------------------------------------------------------------------

  const INLINE_TAGS = { "**": "b", __: "b", "*": "i", _: "i", "~~": "s", "~": "s", "`": "code" };
  const CODE_RULE = /(^|[\s(\u00a0])(`)([^`\s](?:[^`]*[^`\s])?)`$/;
  const INLINE_RULE = /(^|[\s( ])(\*\*|__|~~|\*|_|~|`)([^\s*_~`](?:[^*_~`]*[^\s*_~`])?)\2$/;

  function textBeforeCaret() {
    const selection = getSelection();
    if (!selection.isCollapsed || selection.anchorNode?.nodeType !== Node.TEXT_NODE) return null;
    return { node: selection.anchorNode, offset: selection.anchorOffset, text: selection.anchorNode.data.slice(0, selection.anchorOffset) };
  }

  function selectBack(node, offset, length) {
    const range = document.createRange();
    range.setStart(node, offset - length);
    range.setEnd(node, offset);
    const selection = getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  }

  // At the start of a line: the text node has nothing before it in its block but a <br>.
  function atLineStart(node, editor) {
    let previous = node.previousSibling;
    while (previous && previous.nodeType === 3 && !previous.data) previous = previous.previousSibling;
    const parent = node.parentNode;
    return (!previous || previous.nodeName === "BR") && (parent === editor || ["P", "DIV"].includes(parent.nodeName));
  }

  function markdownShortcuts(editor, event) {
    if (event.inputType !== "insertText" || closestIn(editor, "pre, code")) return;
    const before = textBeforeCaret();
    if (!before) return;
    const { node, offset, text } = before;

    const documentMode = editor.dataset.mode === "document";
    if (documentMode && event.data === " " && atLineStart(node, editor) && !closestIn(editor, "li, blockquote")) {
      const typed = text.replace(/\u00a0/g, " ");
      const heading = { "# ": "H1", "## ": "H2", "### ": "H3" }[typed];
      if (heading || typed === "[] " || typed === "[ ] ") {
        selectBack(node, offset, text.length);
        document.execCommand("delete");
        if (heading) document.execCommand("formatBlock", false, heading);
        else applyFormat(editor, "checklist");
        return;
      }
    }
    if (event.data === " " && atLineStart(node, editor) && !closestIn(editor, "li, blockquote")) {
      const command = { "- ": "insertUnorderedList", "* ": "insertUnorderedList", "> ": "quote" }[text.replace(/ /g, " ")]
        ?? (/^\d+\.[  ]$/.test(text) ? "insertOrderedList" : null);
      if (command) {
        selectBack(node, offset, text.length);
        document.execCommand("delete");
        if (command === "quote") document.execCommand("formatBlock", false, "blockquote");
        else document.execCommand(command);
        return;
      }
    }
    if (event.data === "`" && text === "```" && atLineStart(node, editor)) {
      selectBack(node, offset, 3);
      insertHtml(editor, "<pre><br></pre>");
      return;
    }
    const match = event.data && "*_~`".includes(event.data) && (text.match(CODE_RULE) || text.match(INLINE_RULE));
    if (match) {
      const [, , mark, inner] = match;
      const tag = INLINE_TAGS[mark];
      selectBack(node, offset, inner.length + mark.length * 2);
      insertHtml(editor, `<${tag}>${escapeHtml(inner)}</${tag}>${ZWSP}`);
    }
  }

  // Suggestions: emoji and mentions --------------------------------------------------------------
  // One #suggest popover per page (chat/shell.html), anchored at the caret.

  const suggest = {
    el: null,
    items: [],
    index: 0,
    editor: null,
    trigger: null, // { node, start, end }: the "@nam" or ":tad" text to replace.

    get open() {
      return !!this.el?.matches(":popover-open");
    },

    show(editor, trigger, items) {
      this.el ??= document.getElementById("suggest");
      if (!this.el || !items.length) return this.hide();
      Object.assign(this, { editor, trigger, items, index: 0 });
      this.render();
      if (!this.open) this.el.showPopover();
      const range = document.createRange();
      range.setStart(trigger.node, trigger.start);
      range.setEnd(trigger.node, trigger.end);
      const rect = range.getBoundingClientRect();
      const height = this.el.offsetHeight;
      const left = Math.max(8, Math.min(rect.left, window.innerWidth - this.el.offsetWidth - 8));
      const top = rect.top - height - 6 > 8 ? rect.top - height - 6 : rect.bottom + 6;
      Object.assign(this.el.style, { inset: "auto", left: `${left}px`, top: `${top}px` });
    },

    render() {
      this.el.innerHTML = `<ul role="listbox" class="py-1">${this.items
        .map(
          (item, i) => `<li role="option" data-suggest-index="${i}" aria-selected="${i === this.index}"
            class="flex cursor-pointer items-center gap-2 px-3 py-1.5 text-[15px] text-fg aria-selected:bg-link aria-selected:text-white">${item.html}</li>`,
        )
        .join("")}</ul>`;
      this.el.querySelector("[aria-selected=true]")?.scrollIntoView({ block: "nearest" });
    },

    move(step) {
      this.index = (this.index + step + this.items.length) % this.items.length;
      this.render();
    },

    hide() {
      if (this.open) this.el.hidePopover();
      this.items = [];
    },

    choose(i = this.index) {
      const item = this.items[i];
      const { editor, trigger } = this;
      this.hide();
      if (!item) return;
      selectBack(trigger.node, trigger.end, trigger.end - trigger.start);
      if (item.text) document.execCommand("insertText", false, item.text);
      else {
        document.execCommand("delete");
        const template = document.createElement("template");
        template.innerHTML = item.insertHtml.replace(/&nbsp;$/, "");
        insertNode(editor, template.content.firstElementChild);
      }
      if (item.emoji) window.Tether.emojiData.record(item.emoji);
      sync(editor);
    },
  };

  document.addEventListener("click", (event) => {
    const option = event.target.closest?.("#suggest [data-suggest-index]");
    if (option) suggest.choose(Number(option.dataset.suggestIndex));
  });

  let members = null;
  function loadMembers(editor) {
    members ??= fetch(editor.dataset.membersUrl, { headers: { "HX-Request": "true" } }).then((r) => (r.ok ? r.json() : []));
    return members;
  }

  // Channels change more often than people (new ones, joins), so they're fetched again after a minute.
  let channels = null;
  let channelsAt = 0;
  function loadChannels(editor) {
    if (!channels || Date.now() - channelsAt > 60_000) {
      channelsAt = Date.now();
      channels = fetch(editor.dataset.channelsUrl, { headers: { "HX-Request": "true" } }).then((r) => (r.ok ? r.json() : []));
    }
    return channels;
  }

  const LOCK = '<svg viewBox="0 0 20 20" fill="currentColor" class="size-3.5 shrink-0 opacity-70" aria-hidden="true"><path fill-rule="evenodd" d="M10 1a4.5 4.5 0 0 0-4.5 4.5V9H5a2 2 0 0 0-2 2v6a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-6a2 2 0 0 0-2-2h-.5V5.5A4.5 4.5 0 0 0 10 1Zm3 8V5.5a3 3 0 1 0-6 0V9h6Z" clip-rule="evenodd"/></svg>';

  async function suggestChannels(editor, trigger, query) {
    // In a canvas, "# " at the start of a line is a heading: wait for a letter.
    if (!editor.dataset.channelsUrl || (editor.dataset.mode === "document" && !query)) return suggest.hide();
    const q = query.toLowerCase();
    const list = await loadChannels(editor);
    const items = list
      .filter((c) => c.name.startsWith(q) || c.name.split(/[-_]/).some((w) => w.startsWith(q)))
      .sort((a, b) => b.name.startsWith(q) - a.name.startsWith(q))
      .slice(0, 8)
      .map((c) => ({
        insertHtml: `<span class="mention mention-channel" contenteditable="false" data-channel="${escapeHtml(c.id)}">${c.private ? LOCK.replace('class="size-3.5 shrink-0 opacity-70"', 'class="mention-lock"') : "#"}${escapeHtml(c.name)}</span>&nbsp;`,
        html: `<span class="flex w-5 shrink-0 justify-center font-bold opacity-70">${c.private ? LOCK : "#"}</span>
          <span class="truncate font-bold">${escapeHtml(c.name)}</span>
          <span class="truncate text-[13px] opacity-70">${escapeHtml(c.topic || "")}</span>`,
      }));
    suggest.show(editor, trigger, items);
  }

  async function suggestions(editor) {
    const before = textBeforeCaret();
    if (!before || closestIn(editor, "pre, code")) return suggest.hide();
    const { node, offset, text } = before;
    const match = text.match(/(?:^|[\s( ])([:@#])([^\s:@#]*)$/);
    if (!match) return suggest.hide();
    const [, sign, query] = match;
    const trigger = { node, start: offset - query.length - 1, end: offset };
    if (sign === "#") return suggestChannels(editor, trigger, query);

    if (sign === ":") {
      if (query.length < 2) return suggest.hide();
      const data = await window.Tether.emojiData.load();
      const items = data.search(query, 8).map(([emoji, , codes]) => {
        const code = codes.split(" ")[0];
        return { emoji, text: emoji, html: `<span class="text-xl leading-none">${emoji}</span><span class="truncate">:${escapeHtml(code)}:</span>` };
      });
      return suggest.show(editor, trigger, items);
    }

    if (!editor.dataset.membersUrl) return suggest.hide();
    const people = await loadMembers(editor);
    const q = query.toLowerCase();
    const items = people
      .filter((m) => !q || m.name.toLowerCase().split(/\s+/).some((w) => w.startsWith(q)) || m.name.toLowerCase().startsWith(q))
      .slice(0, 8)
      .map((m) => ({
        insertHtml: `<span class="mention" contenteditable="false" data-mention="${m.id}">@${escapeHtml(m.name)}</span>&nbsp;`,
        html: `<span class="inline-flex size-5 shrink-0 items-center justify-center rounded text-[9px] font-bold ${m.color}">${escapeHtml(m.initials)}</span>
          <span class="truncate font-bold">${escapeHtml(m.name)}</span>
          ${m.agent ? '<span class="rounded-sm bg-badge px-1 text-[10px] font-bold text-muted uppercase">Agent</span>' : ""}
          <span class="truncate text-[13px] opacity-70">${escapeHtml(m.title || "")}</span>`,
      }));
    if (editor.dataset.mentionsAll) {
      for (const [special, description] of [["channel", "Notify everyone in this channel"], ["here", "Notify everyone online in this channel"]]) {
        if (special.startsWith(q)) {
          items.push({
            insertHtml: `<span class="mention mention-all" contenteditable="false" data-mention="${special}">@${special}</span>&nbsp;`,
            html: `<span class="font-bold">@${special}</span><span class="truncate text-[13px] opacity-70">${description}</span>`,
          });
        }
      }
    }
    suggest.show(editor, trigger, items);
  }

  // A finished :shortcode: becomes its emoji.
  async function completeShortcode(editor, event) {
    if (event.inputType !== "insertText" || event.data !== ":" || closestIn(editor, "pre, code")) return false;
    const before = textBeforeCaret();
    const match = before?.text.match(/(?:^|[\s( ]):([a-z0-9_+-]{2,}):$/);
    if (!match) return false;
    const emoji = (await window.Tether.emojiData.load()).byCode.get(match[1]);
    if (!emoji) return false;
    selectBack(before.node, before.offset, match[1].length + 2);
    document.execCommand("insertText", false, emoji);
    return true;
  }

  // Checklists: clicking an item's box (drawn left of the item, so the click lands at a
  // negative offset) checks or unchecks it.
  document.addEventListener("mousedown", (event) => {
    const item = event.target.closest?.("[data-editor] ul[data-checklist] > li");
    if (!item || event.target !== item || event.offsetX >= 0) return;
    event.preventDefault();
    item.dataset.checked = String(item.dataset.checked !== "true");
    sync(editorOf(item));
  });

  // Events -------------------------------------------------------------------------------------

  document.addEventListener("input", async (event) => {
    const editor = event.target.closest?.("[data-editor]");
    if (!editor) return;
    markdownShortcuts(editor, event);
    // A new item in a checklist (Enter) is copied from the one before, checked state and all.
    for (const item of editor.querySelectorAll("ul[data-checklist] > li:not([data-checked])")) item.dataset.checked = "false";
    for (const item of editor.querySelectorAll("ul[data-checklist] > li[data-checked=true]")) {
      if (!item.textContent.trim() && !item.querySelector(".mention")) item.dataset.checked = "false";
    }
    if (!(await completeShortcode(editor, event))) await suggestions(editor);
    sync(editor);
  });

  document.addEventListener("keydown", (event) => {
    const editor = event.target.closest?.("[data-editor]");
    if (!editor || event.isComposing) return;

    if (suggest.open && suggest.editor === editor) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        return suggest.move(event.key === "ArrowDown" ? 1 : -1);
      }
      if (event.key === "Enter" || event.key === "Tab") {
        event.preventDefault();
        return suggest.choose();
      }
      if (event.key === "Escape") {
        event.preventDefault();
        return suggest.hide();
      }
    }

    if (modKey(event)) {
      const shortcut = SHORTCUTS.find((s) => s.code === event.code && !!s.shift === event.shiftKey && !!s.alt === event.altKey);
      if (shortcut) {
        event.preventDefault();
        if (shortcut.format) applyFormat(editor, shortcut.format);
      }
      return;
    }

    if (event.key === "Escape" && editor.hasAttribute("data-edit")) {
      event.preventDefault();
      formOf(editor).querySelector("[data-cancel]")?.click();
      return;
    }
    if (event.key !== "Enter") return;

    const pre = closestIn(editor, "pre");
    if (pre && !event.shiftKey) {
      event.preventDefault();
      // Enter on an empty last line leaves the code block.
      const caret = getSelection().getRangeAt(0);
      const before = document.createRange();
      before.setStart(pre, 0);
      before.setEnd(caret.startContainer, caret.startOffset);
      const after = document.createRange();
      after.setStart(caret.endContainer, caret.endOffset);
      after.setEnd(pre, pre.childNodes.length);
      const textBefore = preText(before.cloneContents());
      if (!preText(after.cloneContents()).replace(/\n$/, "") && (textBefore === "" || textBefore.endsWith("\n"))) {
        const code = preText(pre).replace(/\n+$/, "");
        pre.textContent = code;
        const p = document.createElement("p");
        p.innerHTML = "<br>";
        pre.after(p);
        if (!code) pre.remove();
        const range = document.createRange();
        range.setStart(p, 0);
        getSelection().removeAllRanges();
        getSelection().addRange(range);
      } else {
        document.execCommand("insertLineBreak");
      }
      sync(editor);
      return;
    }
    if (editor.dataset.mode === "document") return; // Enter is a new paragraph (or item); Shift+Enter a line break.
    if (event.shiftKey) {
      if (closestIn(editor, "li")) {
        event.preventDefault();
        document.execCommand("insertParagraph"); // A new item; on an empty one, leaves the list.
        sync(editor);
      }
      return; // Elsewhere the browser inserts a line break.
    }
    event.preventDefault();
    sync(editor);
    if (!isEmpty(editor) || hasAttachments(formOf(editor))) formOf(editor).requestSubmit();
  });

  // Paste as plain text: formatting from other apps isn't something Markdown can keep. Pasted
  // files are uploads.js's.
  document.addEventListener("paste", (event) => {
    const editor = event.target.closest?.("[data-editor]");
    if (!editor || event.clipboardData.files.length) return;
    event.preventDefault();
    document.execCommand("insertText", false, event.clipboardData.getData("text/plain"));
    sync(editor);
  });
  document.addEventListener("drop", (event) => {
    if (event.target.closest?.("[data-editor]") && !event.dataTransfer.files.length) event.preventDefault();
  });

  document.addEventListener("focusout", (event) => {
    const editor = event.target.closest?.("[data-editor]");
    if (editor) {
      setTimeout(() => {
        syncFormatBar(formOf(editor));
        if (!editor.contains(document.activeElement)) suggest.hide();
      });
    }
  });

  // After a message is sent, empty the composer and jump to the newest message.
  document.addEventListener("htmx:afterRequest", (event) => {
    const form = event.detail.elt;
    if (!form.matches?.("form[data-composer-form]") || !event.detail.successful) return;
    const editor = form.querySelector("[data-editor]");
    form.querySelector("[data-uploads]")?.replaceChildren();
    clear(editor);
    editor.focus();
    form.closest("[data-scroll-root]")?.querySelector("[data-scroller]")?.scrollTo({ top: 0 });
  });

  window.TetherEditor = { toMarkdown, insertText, insertNode, clear, init, sync };
})();
