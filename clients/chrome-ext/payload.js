// Pure helpers for the page script and the service worker. No chrome.* calls.
(function (root) {
  // Drop an injected "[SKV memory ...]" block so it is not saved as the user's words.
  function stripSkvMemory(text) {
    const s = String(text || "").replace(/\[SKV memory[^\]]*\][\s\S]*?(?:\n[ \t]*\n|$)/g, "");
    return s.replace(/^\s+|\s+$/g, "");
  }

  function sessionIdFromUrl(href) {
    let u;
    try { u = new URL(String(href || "")); } catch (e) { return ""; }
    const parts = u.pathname.split("/").filter(Boolean);
    function after(name) {
      const i = parts.indexOf(name);
      return i >= 0 && parts[i + 1] ? decodeURIComponent(parts[i + 1]) : "";
    }
    // ChatGPT: /c/<id>
    const chatgpt = after("c");
    if (chatgpt) return chatgpt;
    // Gemini: /app/<id> (bare /app is a new chat)
    const gemini = after("app");
    if (gemini) return gemini;
    // DeepSeek: .../s/<id>
    const sAt = parts.lastIndexOf("s");
    if (sAt >= 0 && parts[sAt + 1]) return decodeURIComponent(parts[sAt + 1]);
    const chats = after("chats") || after("chat");
    if (chats && chats !== "s") return chats;
    const q = u.searchParams.get("conversation") || u.searchParams.get("chatId") || u.searchParams.get("chat");
    return q ? String(q) : "";
  }

  function chatStorageKey(href) {
    const id = sessionIdFromUrl(href);
    if (id) return "id:" + id;
    try {
      const u = new URL(String(href || ""));
      return "url:" + u.origin + u.pathname.replace(/\/+$/, "");
    } catch (e) {
      return "url:" + String(href || "");
    }
  }

  function isChatSkipped(map, key) {
    return !!(map && key && map[key]);
  }

  function setChatSkipped(map, key, on) {
    const next = Object.assign({}, map || {});
    if (!key) return next;
    if (on) next[key] = true;
    else delete next[key];
    return next;
  }

  // Composer and send button must both be real editable/clickable nodes.
  // If this is false, Enter interception stays off so the site can send normally.
  function enterSelectorsOk(adapter, doc) {
    try {
      if (!adapter || typeof adapter.composer !== "function" || typeof adapter.sendButton !== "function" || !doc) return false;
      const c = adapter.composer(doc);
      const b = adapter.sendButton(doc);
      if (!c || !b || c.nodeType !== 1 || b.nodeType !== 1) return false;
      const tag = String(c.tagName || "").toUpperCase();
      const ce = c.getAttribute ? String(c.getAttribute("contenteditable") || "").toLowerCase() : "";
      const hasCE = !!(c.hasAttribute && c.hasAttribute("contenteditable"));
      const editable = tag === "TEXTAREA" || tag === "INPUT" || c.isContentEditable === true || (hasCE && ce !== "false");
      return editable;
    } catch (e) {
      return false;
    }
  }

  const api = { stripSkvMemory, sessionIdFromUrl, chatStorageKey, isChatSkipped, setChatSkipped, enterSelectorsOk };
  root.SKVPayload = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof self !== "undefined" ? self : globalThis);
