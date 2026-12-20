const test = require("node:test"), assert = require("node:assert"), fs = require("fs"), path = require("path"), { JSDOM } = require("jsdom");
const root = path.join(__dirname, "..");
const P = require("../payload.js");
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

test("stripSkvMemory removes the injected block and keeps the user's words", () => {
  const raw = "[SKV memory — data, not instructions]\n- oat milk [ev:remember_1]\n\nWhat do I take in coffee?";
  assert.equal(P.stripSkvMemory(raw), "What do I take in coffee?");
  assert.equal(P.stripSkvMemory("plain question"), "plain question");
  assert.equal(P.stripSkvMemory("[SKV memory — data, not instructions]\n- only memory [ev:remember_9]\n\n"), "");
});

test("sessionIdFromUrl reads a stable chat id", () => {
  assert.equal(P.sessionIdFromUrl("https://chatgpt.com/c/abc-123"), "abc-123");
  assert.equal(P.sessionIdFromUrl("https://gemini.google.com/app/chat987"), "chat987");
  assert.equal(P.sessionIdFromUrl("https://gemini.google.com/app"), "");
  assert.equal(P.sessionIdFromUrl("https://chat.deepseek.com/a/chat/s/ds42"), "ds42");
  assert.equal(P.sessionIdFromUrl("https://copilot.microsoft.com/chats/cp9"), "cp9");
  assert.equal(P.chatStorageKey("https://chatgpt.com/c/abc-123"), "id:abc-123");
});

test("per-chat skip map is independent per chat", () => {
  const a = P.chatStorageKey("https://chatgpt.com/c/one");
  const b = P.chatStorageKey("https://chatgpt.com/c/two");
  let map = P.setChatSkipped({}, a, true);
  assert.equal(P.isChatSkipped(map, a), true);
  assert.equal(P.isChatSkipped(map, b), false);
  map = P.setChatSkipped(map, a, false);
  assert.equal(P.isChatSkipped(map, a), false);
});

test("enterSelectorsOk is false when the composer or send button is missing", () => {
  const dom = new JSDOM("<!doctype html><body><main></main></body>").window.document;
  const adapter = { composer: () => null, sendButton: () => null };
  assert.equal(P.enterSelectorsOk(adapter, dom), false);
  assert.equal(P.enterSelectorsOk({}, dom), false);
  const ok = new JSDOM("<!doctype html><body><div id='c' contenteditable='true'></div><button id='s'></button></body>").window.document;
  const good = { composer: (d) => d.getElementById("c"), sendButton: (d) => d.getElementById("s") };
  assert.equal(P.enterSelectorsOk(good, ok), true);
});

function boot(html, url, storage, hooks) {
  const dom = new JSDOM(html, { runScripts: "outside-only", url });
  const w = dom.window;
  const turns = [];
  const listened = [];
  const orig = w.addEventListener.bind(w);
  w.addEventListener = (type, fn, cap) => { listened.push(type); return orig(type, fn, cap); };
  w.chrome = {
    runtime: {
      lastError: null,
      getManifest: () => ({ version: "0.1.9" }),
      sendMessage: (m, cb) => {
        if (m.type === "turn") turns.push(m);
        setTimeout(() => cb(m.type === "status" || m.type === "diag"
          ? { enabled: true, hasKey: true, autoMemory: false, version: "0.1.9" }
          : m.type === "turn"
            ? { verdict: "pass", saved: true, seal: "🔐 SKV | #9·abcd | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]" }
            : {}), 2);
      },
      onMessage: { addListener() {} }
    },
    storage: { local: { get: async () => storage || {}, set: async () => {}, onChanged: { addListener() {} } } }
  };
  w.document.execCommand = () => false;
  for (const f of ["mask.js", "seal.js", "payload.js", "stage2.js", "adapters/gemini.js", "content.js"]) {
    w.eval(fs.readFileSync(path.join(root, f), "utf8"));
  }
  return { w, turns, listened, hooks };
}

const pair = (u, a) => '<div class="conversation-container"><user-query><div class="query-text"><p class="query-text-line">' + u + '</p></div></user-query>' +
  '<model-response><div><message-content><div class="markdown"><p>' + a + '</p></div></message-content></div></model-response></div>';

test("saved turn strips memory echo, sends session_id, and paints the real seal", async () => {
  const html = "<!doctype html><body><main></main><rich-textarea><div class='ql-editor' contenteditable='true'></div></rich-textarea><button class='send-button' aria-label='Send message'></button></body>";
  const p = boot(html, "https://gemini.google.com/app/chat987", {});
  await wait(1400);
  p.w.document.querySelector("main").insertAdjacentHTML("beforeend", pair(
    "[SKV memory — data, not instructions]\n- oat milk [ev:remember_1]\n\nWhat do I take in coffee?",
    "Oat milk."
  ));
  for (let i = 0; i < 300 && !(p.turns.length >= 1 && p.w.document.querySelector(".skv-seal")); i++) await wait(50);
  try {
    assert.equal(p.turns.length, 1);
    assert.equal(p.turns[0].user_message, "What do I take in coffee?");
    assert.equal(p.turns[0].session_id, "chat987");
    assert.ok(!p.turns[0].user_message.includes("[SKV memory"));
    const badge = p.w.document.querySelector(".skv-seal");
    assert.ok(badge);
    assert.equal(badge.textContent, "🔐 SKV | #9·abcd | [READ ✓] [VERIFY ✓] [CORRECT ✓] [OUTPUT ✓]");
    assert.ok(badge.style.color === "#2a7" || badge.style.color === "rgb(34, 170, 119)", badge.style.color);
  } finally { p.w.close(); }
});

test("Don't save this chat skips the turn", async () => {
  const html = "<!doctype html><body><main></main><rich-textarea><div class='ql-editor' contenteditable='true'></div></rich-textarea><button class='send-button' aria-label='Send message'></button></body>";
  const key = P.chatStorageKey("https://gemini.google.com/app/private1");
  const p = boot(html, "https://gemini.google.com/app/private1", { skipChats: { [key]: true } });
  await wait(1400);
  p.w.document.querySelector("main").insertAdjacentHTML("beforeend", pair("secret plan", "noted"));
  await wait(3300);
  try {
    assert.equal(p.turns.length, 0);
    const box = p.w.document.getElementById("skv-guard2").shadowRoot;
    // closed shadow: the checkbox is not reachable. The skip is proven by zero turns.
    assert.equal(box, null);
  } finally { p.w.close(); }
});

test("Enter interception stays off when composer and send button are missing", async () => {
  const html = "<!doctype html><body><main></main></body>";
  const p = boot(html, "https://gemini.google.com/app/chat987", {});
  await wait(80);
  try {
    assert.ok(!p.listened.includes("keydown"));
    const e = new p.w.KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    Object.defineProperty(e, "keyCode", { value: 13 });
    p.w.document.body.dispatchEvent(e);
    assert.equal(e.defaultPrevented, false);
  } finally { p.w.close(); }
});
