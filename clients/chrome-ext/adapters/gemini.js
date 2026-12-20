// Gemini (gemini.google.com) adapter (0.3.0).
// Captures user prompts and model responses on Gemini chat pages without duplicates, empty strings, or non-chat pages.
(function (root) {
  const S = {
    composer: ["rich-textarea .ql-editor[contenteditable='true']", ".ql-editor[contenteditable='true']", "[contenteditable='true'][role='textbox']", "textarea"],
    user: ["user-query", "user-query-content", ".user-query-container", "[data-test-id='user-query']", "[id^='user-query-content']"],
    assistant: ["model-response", ".model-response-container", "[data-test-id='model-response']"],
    assistantText: ["message-content .markdown", ".model-response-text .markdown", "message-content", ".markdown"],
    userText: [".query-text", "[id^='user-query-content'] .query-text", ".query-content", ".user-query-bubble-with-background"],
    userLines: ".query-text-line",
    hidden: [".cdk-visually-hidden", ".visually-hidden", ".sr-only", "[aria-hidden='true']", "[hidden]", "button", "[role='button']", "mat-icon", "svg", "textarea", "input", "script", "style", "edit-button", "copy-button", ".edit-container"],
    send: ["button.send-button:not(.stop)", "button[aria-label='Send message']", "button[data-test-id='send-button']", "button[aria-label*='Send' i]", "button[aria-label*='Отправ' i]"],
    stop: ["button[aria-label='Stop response']", "button.send-button.stop", "button[aria-label*='Stop' i]"],
    copy: ["copy-button button", "button[aria-label='Copy']", "button[data-test-id='copy-button']", "button[aria-label^='Copy' i]"]
  };
  const first = (el, list) => { for (const s of list) { try { const r = el.querySelector(s); if (r) return r; } catch (e) {} } return null; };
  const txt = (el) => ((el.innerText !== undefined && el.innerText !== "" ? el.innerText : el.textContent) || "").trim();
  const isHiddenEl = (el) => !el || el.hidden || el.getAttribute("aria-hidden") === "true" || !!(el.closest && el.closest("nav, aside, [role='navigation'], [role='dialog'], [hidden], [aria-hidden='true']"));
  const CHAT_PATH = /^\/(?:$|app(?:\/|$)|u\/\d+\/app(?:\/|$)|gem\/[^/]+(?:\/|$)|share\/[^/]+(?:\/|$))/i;
  function isChatUrl(href) {
    if (!href || href === "about:blank") return true;   // unit-test fixtures without URL
    let u;
    try { u = new URL(String(href)); } catch (e) { return false; }
    if (!/(^|\.)gemini\.google\.com$/.test(u.hostname)) return false;
    return CHAT_PATH.test(u.pathname || "/");
  }
  function isChatPage(doc) {
    try {
      const href = (doc && doc.location && doc.location.href) || "";
      return isChatUrl(href);
    } catch (e) { return true; }
  }
  const adapter = {
    id: "gemini", verified: true, selectors: S,
    matches: (host) => /(^|\.)gemini\.google\.com$/.test(host),
    isChatUrl,
    isChatPage,
    turns(doc) {
      if (!doc || !isChatPage(doc)) return [];
      const out = [];
      for (const role of ["user", "assistant"]) for (const s of S[role]) {
        let n = []; try { n = doc.querySelectorAll(s); } catch (e) {}
        for (const el of n) {
          if (isHiddenEl(el)) continue;
          if (!out.some((o) => o.el === el || o.el.contains(el) || el.contains(o.el))) out.push({ role, el });
        }
      }
      out.sort((a, b) => (a.el.compareDocumentPosition(b.el) & 4 ? -1 : 1));
      const mapped = [];
      for (const t of out) {
        const text = adapter.textOf(t.el, t.role);
        if (!text) continue;   // drop empty placeholders / attachment-only shells
        const id = adapter.idOf(t.el);
        const prev = mapped[mapped.length - 1];
        if (prev && prev.role === t.role && id && prev.id === id && prev.text === text) continue;
        mapped.push({ role: t.role, el: t.el, id, text });
      }
      return mapped;
    },
    idOf(el) { const c = el.closest(".conversation-container[id], [data-response-id]") || el.querySelector("[id^='model-response-message-content'], [data-response-id]");
      return (c && (c.getAttribute("data-response-id") || c.id)) || el.id || ""; },
    textOf(el, role) {
      if (role === "assistant") {
        const parts = el.querySelectorAll(S.assistantText[0]);   // answer only; skips "thinking" parts
        if (parts.length) return Array.from(parts).map(txt).filter(Boolean).join("\n").trim();
      }
      if (role === "user") {
        const b = first(el, S.userText) || el;
        const c = b.cloneNode(true);
        for (const h of S.hidden) { try { c.querySelectorAll(h).forEach((x) => x.remove()); } catch (e) {} }
        const lineNodes = c.querySelectorAll(S.userLines);
        if (lineNodes.length) {
          const joined = Array.from(lineNodes).map(txt).filter(Boolean).join("\n").trim();
          if (joined) return adapter.cleanUser(joined);
        }
        return adapter.cleanUser(txt(c));
      }
      const b = first(el, S.assistantText.slice(1)) || el;
      const c = b.cloneNode(true); c.querySelectorAll("button").forEach((x) => x.remove());
      return txt(c);
    },
    cleanUser(t) {
      let s = String(t || "").replace(/\r/g, "").replace(/^\s*(Ваш запрос|Вы сказали|You said|Your prompt)\s*[:\n]?\s*/i, "").trim();
      if (!s) return "";
      const lines = s.split("\n").map((l) => l.trim()).filter(Boolean);
      if (lines.length >= 2 && lines.length % 2 === 0) {
        const half = lines.length / 2;
        if (lines.slice(0, half).join("\n") === lines.slice(half).join("\n")) return lines.slice(0, half).join("\n");
      }
      const n = s.replace(/\s+/g, " ").trim(), h = n.length;
      for (const cut of [Math.floor((h - 1) / 2), Math.floor(h / 2)]) {   // "X X" (same text twice) -> "X"
        const a = n.slice(0, cut).trim(), b = n.slice(cut).trim();
        if (a && a === b) return a;
      }
      return s;
    },
    sendButton(doc) { return isChatPage(doc) ? first(doc, S.send) : null; },
    // Gemini: done = no "Stop response" button anywhere; Copy on the response is a hint only.
    doneParts(doc, el) {
      const stop = !!first(doc, S.stop);
      const copy = !!(first(el, S.copy) || (el.parentElement && first(el.parentElement, S.copy)));
      return { stop, state: null, copy, done: !stop };
    },
    isReplyDone(doc, el) { return adapter.doneParts(doc, el).done; },
    isStreaming(doc) { return isChatPage(doc) && !!first(doc, S.stop); },
    lastPair(doc) {
      const t = adapter.turns(doc);
      for (let i = t.length - 1; i >= 0; i--) {
        if (t[i].role !== "assistant") continue;
        for (let j = i - 1; j >= 0; j--) if (t[j].role === "user") return { user: t[j], assistant: t[i] };
        return { user: null, assistant: t[i] };
      }
      return null;
    },
    diag(doc) {
      const t = adapter.turns(doc), p = adapter.lastPair(doc);
      return { adapter: adapter.id + (isChatPage(doc) ? "" : " (non-chat)"), users: t.filter((x) => x.role === "user").length, assistants: t.filter((x) => x.role === "assistant").length,
        parts: p ? adapter.doneParts(doc, p.assistant.el) : null, composer: !!adapter.composer(doc) };
    },
    composer(doc) { return isChatPage(doc) ? first(doc, S.composer) : null; },
    composerText(doc) { const c = adapter.composer(doc); return c ? (c.tagName === "TEXTAREA" ? c.value : txt(c)).trim() : ""; },
    setComposerText(doc, text) {
      const c = adapter.composer(doc); if (!c) return false;
      c.focus();
      if (c.tagName === "TEXTAREA") { c.value = text; c.dispatchEvent(new Event("input", { bubbles: true })); return true; }
      let ok = false;
      try {
        const sel = doc.getSelection && doc.getSelection();
        if (sel) { const r = doc.createRange(); r.selectNodeContents(c); sel.removeAllRanges(); sel.addRange(r); }
        ok = doc.execCommand && doc.execCommand("insertText", false, text);
      } catch (e) { ok = false; }
      if (!ok) { c.innerHTML = ""; text.split("\n").forEach((l) => { const p = doc.createElement("p"); p.textContent = l; c.appendChild(p); }); }
      const IE = (doc.defaultView && doc.defaultView.InputEvent) || Event;
      c.dispatchEvent(new IE("input", { bubbles: true, inputType: "insertText", data: text }));
      return true;
    }
  };
  root.SKVAdapters = (root.SKVAdapters || []).concat([adapter]);
  if (typeof module !== "undefined") module.exports = adapter;
})(typeof self !== "undefined" ? self : globalThis);
