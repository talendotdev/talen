// Typing indicators (chat.services.typing). Two halves:
//
// - Sending: a composer with data-typing-url (<c-composer typing=…>, the main composer and a
//   thread's reply box; not the inline edit, task boxes or canvases) pings that URL on real
//   input, at most every PING_MS while you keep typing. Emptying the composer sends a stop;
//   sending the message needs none (the server clears it on send), and so does the composer
//   going away (a swap removing it, or leaving the page: a beacon).
// - Showing: live `typing` events (tether.js re-dispatches them as `tether:typing`) fill the
//   [data-typing-indicator] (<c-typing-indicator>) for that conversation and thread. Each entry
//   lasts the `seconds` its ping says (6 for people, up to 15 for agents) unless renewed. The
//   server never sends you your own typing.
// Loaded after tether.js.

(() => {
  const PING_MS = 3000;
  const ZWSP = "​";
  const headers = () => JSON.parse(document.body.getAttribute("hx-headers") || "{}");

  // Sending ------------------------------------------------------------------------------------

  const lastPing = new WeakMap(); // form -> time of the last ping (0 after a stop or a send)

  const isEmpty = (editor) =>
    !editor.textContent.replaceAll(ZWSP, "").trim() && !editor.querySelector(".mention, li, pre, blockquote, img");

  function post(form, stop) {
    const data = new FormData();
    if (form.dataset.typingThread) data.append("thread", form.dataset.typingThread);
    if (stop) data.append("stop", "1");
    fetch(form.dataset.typingUrl, { method: "POST", body: data, headers: headers(), keepalive: stop }).catch(() => {});
  }

  document.addEventListener("input", (event) => {
    if (!event.isTrusted) return; // Real typing only, not content set by a script.
    const editor = event.target.closest?.("[data-editor]");
    const form = editor?.closest("form[data-typing-url]");
    if (!form) return;
    const now = Date.now();
    if (isEmpty(editor)) {
      if (lastPing.get(form)) post(form, true);
      lastPing.set(form, 0);
    } else if (now - (lastPing.get(form) || 0) >= PING_MS) {
      lastPing.set(form, now);
      post(form, false);
    }
  });

  // Sent: the server has already cleared it for everyone.
  document.addEventListener("htmx:afterRequest", (event) => {
    const form = event.detail.elt;
    if (form.matches?.("form[data-typing-url]") && event.detail.successful) lastPing.set(form, 0);
  });

  // A composer going away while you type in it (the thread pane closed, another page swapped in,
  // or the page itself unloading) ends it at once for the others rather than after it expires.
  const typingIn = (form) => lastPing.get(form) && Date.now() - lastPing.get(form) < 6000;

  function leave(form) {
    if (!typingIn(form)) return;
    lastPing.set(form, 0);
    post(form, true);
  }

  document.addEventListener("htmx:beforeCleanupElement", (event) => {
    if (event.target.matches?.("form[data-typing-url]")) leave(event.target);
  });
  // Closing the thread pane empties it without htmx (tether.js), so catch the click first.
  document.addEventListener(
    "click",
    (event) => {
      if (!event.target.closest?.("[data-close-thread], [data-close-pane]")) return;
      for (const form of document.querySelectorAll("#thread-pane form[data-typing-url]")) leave(form);
    },
    true,
  );
  // tether.js announces moving to another page of the workspace before it swaps.
  document.addEventListener("tether:navigate", () => {
    for (const form of document.querySelectorAll("form[data-typing-url]")) leave(form);
  });

  window.addEventListener("pagehide", () => {
    const token = headers()["X-CSRFToken"];
    for (const form of document.querySelectorAll("form[data-typing-url]")) {
      if (!typingIn(form) || !token) continue;
      // A beacon outlives the page but can't send headers, so the CSRF token goes in the body.
      const data = new FormData();
      data.append("csrfmiddlewaretoken", token);
      data.append("stop", "1");
      if (form.dataset.typingThread) data.append("thread", form.dataset.typingThread);
      navigator.sendBeacon(form.dataset.typingUrl, data);
    }
  });

  // Showing ------------------------------------------------------------------------------------

  const typing = new Map(); // "<conversation>|<thread ts or ''>" -> Map(member id -> {member, timer})

  const keyOf = (conversation, thread) => `${conversation}|${thread || ""}`;

  function name(member, indicator) {
    const span = document.createElement("span");
    span.className = "font-bold text-fg";
    span.textContent = member.name;
    if (member.kind !== "agent") return [span];
    const badge = indicator.querySelector("template[data-typing-agent]")?.content.cloneNode(true);
    return badge ? [span, badge] : [span];
  }

  function render(key) {
    const people = [...(typing.get(key)?.values() ?? [])].map((entry) => entry.member);
    const [conversation, thread] = key.split("|");
    for (const indicator of document.querySelectorAll("[data-typing-indicator]")) {
      if (indicator.dataset.conversation !== conversation || indicator.dataset.thread !== thread) continue;
      const text = indicator.querySelector("[data-typing-text]");
      const parts = [];
      if (people.length === 1) parts.push(...name(people[0], indicator), " is typing…");
      else if (people.length === 2) parts.push(...name(people[0], indicator), " and ", ...name(people[1], indicator), " are typing…");
      else if (people.length > 2) parts.push("Several people are typing…");
      const label = people.length ? people.map((m) => m.name).join(",") : "";
      if (text.dataset.label === label) continue; // Unchanged: don't make screen readers repeat it.
      text.dataset.label = label;
      text.replaceChildren(...parts);
    }
  }

  function forget(key, id) {
    const people = typing.get(key);
    if (!people?.has(id)) return;
    clearTimeout(people.get(id).timer);
    people.delete(id);
    if (!people.size) typing.delete(key);
    render(key);
  }

  document.addEventListener("tether:typing", (event) => {
    const { conversation, thread_ts: thread, member, typing: on, seconds } = event.detail;
    const key = keyOf(conversation, thread);
    if (!on) return forget(key, member.id);
    if (!typing.has(key)) typing.set(key, new Map());
    const people = typing.get(key);
    clearTimeout(people.get(member.id)?.timer);
    const timer = setTimeout(() => forget(key, member.id), (seconds || 6) * 1000);
    people.set(member.id, { member, timer });
    render(key);
  });

  // A dropped connection may have missed the stops: start clean.
  document.addEventListener("tether:reconnected", () => {
    for (const [key, people] of typing) {
      for (const id of [...people.keys()]) forget(key, id);
    }
  });

  // A thread pane opened while someone is typing in it shows them straight away.
  htmx.onLoad((root) => {
    for (const indicator of root.querySelectorAll?.("[data-typing-indicator]") ?? []) {
      render(keyOf(indicator.dataset.conversation, indicator.dataset.thread));
    }
  });
})();
