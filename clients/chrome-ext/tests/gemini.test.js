const test = require("node:test"), assert = require("node:assert");
const fs = require("fs"), path = require("path");
const { JSDOM } = require("jsdom");
const A = require("../adapters/gemini.js");
const dom = () => new JSDOM(fs.readFileSync(path.join(__dirname, "fixtures/gemini_sample.html"), "utf8")).window.document;
test("gemini: host match", () => { assert.ok(A.matches("gemini.google.com")); assert.ok(!A.matches("gemini.google.com.evil.com")); assert.ok(!A.matches("chatgpt.com")); });
test("gemini: turns, ids, answer text without thinking", () => {
  const t = A.turns(dom());
  assert.deepStrictEqual(t.map((x) => x.role + ":" + x.id), ["user:c_r1", "assistant:c_r1"]);
  assert.strictEqual(t[0].text, "Как зовут проект?"); assert.strictEqual(t[1].text, "Проект Сокол-7.");
});
test("gemini: done / streaming via Stop", () => {
  const d = dom(); assert.strictEqual(A.isStreaming(d), false);
  assert.deepStrictEqual(A.diag(d).parts, { stop: false, state: null, copy: true, done: true });
  d.body.insertAdjacentHTML("beforeend", '<button aria-label="Stop response"></button>');
  assert.strictEqual(A.isStreaming(d), true);
});
test("gemini: composer read/write", () => {
  const d = dom(); assert.strictEqual(A.composerText(d), "новый вопрос");
  let n = 0; A.composer(d).addEventListener("input", () => n++);
  A.setComposerText(d, "a\nb"); assert.strictEqual(n, 1); assert.ok(A.composer(d).textContent.includes("b"));
});
test("gemini: user text without screen-reader label and duplicate (live 2026-11-01)", () => {
  const d = new JSDOM('<main><div class="conversation-container" id="c_r2"><user-query><span class="cdk-visually-hidden">Ваш запрос</span><div class="x">What is my test codeword?</div><div class="y">What is my test codeword?</div></user-query>' +
    '<model-response><message-content><div class="markdown"><p>ok</p></div></message-content></model-response></div></main><button class="send-button" aria-label="Send message"></button>').window.document;
  const t = A.turns(d);
  assert.strictEqual(t[0].text, "What is my test codeword?");
  assert.strictEqual(A.cleanUser("Ваш запрос Remember: X.  Remember: X."), "Remember: X.");
  assert.strictEqual(A.cleanUser("hi hi there"), "hi hi there");
  assert.ok(A.sendButton(d));
});
test("gemini: multi-line user prompts, UI garbage stripped, no duplicates or empty shells", () => {
  const d = new JSDOM(
    '<nav><user-query><div class="query-text">Sidebar history item</div></user-query></nav>' +
    '<main>' +
    '<div class="conversation-container" id="c_empty"><user-query><span class="cdk-visually-hidden">You said</span></user-query></div>' +
    '<div class="conversation-container" id="c_m1">' +
    '  <user-query><span class="cdk-visually-hidden">Вы сказали</span><mat-icon>edit</mat-icon><textarea>draft</textarea>' +
    '    <div class="query-text"><p class="query-text-line">Первая строка</p><p class="query-text-line">Вторая строка</p></div>' +
    '    <button aria-label="Edit">edit</button></user-query>' +
    '  <user-query><div class="query-text"><p class="query-text-line">Первая строка</p><p class="query-text-line">Вторая строка</p></div></user-query>' +
    '  <model-response><message-content><div class="markdown"><p>Принял.</p></div></message-content></model-response>' +
    '</div>' +
    '<div class="conversation-container" id="c_m2">' +
    '  <user-query-content><p class="query-text-line">да</p></user-query-content>' +
    '  <model-response><message-content><div class="markdown"><p>Ок.</p></div></message-content></model-response>' +
    '</div>' +
    '</main>',
    { url: "https://gemini.google.com/app/chat123" }
  ).window.document;
  const t = A.turns(d);
  assert.deepStrictEqual(t.map((x) => [x.role, x.id, x.text]), [
    ["user", "c_m1", "Первая строка\nВторая строка"],
    ["assistant", "c_m1", "Принял."],
    ["user", "c_m2", "да"],
    ["assistant", "c_m2", "Ок."]
  ]);
  assert.strictEqual(A.cleanUser("Line 1\nLine 2\nLine 1\nLine 2"), "Line 1\nLine 2");
});
test("gemini: non-chat pages on gemini.google.com are ignored", () => {
  assert.strictEqual(A.isChatUrl("https://gemini.google.com/app"), true);
  assert.strictEqual(A.isChatUrl("https://gemini.google.com/app/abc123"), true);
  assert.strictEqual(A.isChatUrl("https://gemini.google.com/u/0/app/abc123"), true);
  assert.strictEqual(A.isChatUrl("https://gemini.google.com/gem/mygem/chat1"), true);
  assert.strictEqual(A.isChatUrl("https://gemini.google.com/settings"), false);
  assert.strictEqual(A.isChatUrl("https://gemini.google.com/saved-info"), false);
  assert.strictEqual(A.isChatUrl("https://gemini.google.com/extensions"), false);
  const nonChat = new JSDOM(
    '<main><user-query><div class="query-text">Saved info item</div></user-query></main><textarea></textarea><button class="send-button"></button>',
    { url: "https://gemini.google.com/saved-info" }
  ).window.document;
  assert.deepStrictEqual(A.turns(nonChat), []);
  assert.strictEqual(A.composer(nonChat), null);
  assert.strictEqual(A.sendButton(nonChat), null);
});
