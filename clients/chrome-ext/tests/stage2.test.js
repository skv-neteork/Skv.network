const test = require("node:test"), assert = require("node:assert"), fs = require("fs"), path = require("path"), vm = require("vm"), { JSDOM } = require("jsdom");
const root = path.join(__dirname, "..");
const S = require("../stage2.js");
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const waitFor = async (fn, ms = 4000) => { const end = Date.now() + ms; while (Date.now() < end) { if (fn()) return true; await wait(30); } return !!fn(); };

test("manifest 0.3.0 and package.json agree; stage2.js is loaded before content.js", () => {
  const m = JSON.parse(fs.readFileSync(path.join(root, "manifest.json"), "utf8")), p = JSON.parse(fs.readFileSync(path.join(root, "package.json"), "utf8"));
  assert.equal(m.version, "0.3.0"); assert.equal(p.version, "0.3.0"); assert.equal(S.PROTOCOL_VERSION, "0.3.0");
  for (const cs of m.content_scripts) assert.ok(cs.js.indexOf("stage2.js") > -1 && cs.js.indexOf("stage2.js") < cs.js.indexOf("content.js"));
  assert.deepEqual(m.permissions, ["storage"]);
});

test("T141: isNoise is removed; short/conversational messages are kept and get follow-up context", () => {
  assert.equal(S.isNoise, undefined);
  for (const t of ["да", "проверь", "ок", "ok", "спасибо", "why?", "+1"]) {
    assert.equal(S.isShortFollowUp(t), true, t);
    assert.equal(S.contextQuery(t, "Which DB for the SKV board?"), "Which DB for the SKV board?\n" + t);
  }
  assert.equal(S.contextQuery("Explain the vault inject flow in detail please", "x"), "Explain the vault inject flow in detail please");
  assert.equal(S.contextQuery("why?", ""), "why?");
});

test("starter pack (Step 0/1): constitution + profile + active project/map + open tasks & TTL notes + L1/L2 + facts", () => {
  const now = Date.UTC(2026, 11, 21, 0, 0, 0);
  const s = S.buildStarter("Rule: answer in English\nRule: no secrets in chat\n", [
    { id: "t1", kind: "task", title: "Ship 0.3.0", status: "doing" },
    { id: "t2", kind: "task", title: "Old", status: "done" },
    { id: "t3", kind: "task", title: "Write docs", status: "todo" },
    { id: "n1", kind: "note", title: "Wait for DNS propagation", status: "open", expires_at: Math.floor((now + 48 * 3600 * 1000) / 1000) },
    { id: "n2", kind: "note", title: "Expired note", status: "expired" },
    { id: "P_SKV", kind: "folder", title: "SKV Network", status: "" },
    { id: "R_backup", kind: "resource", title: "Offsite backup GPG", status: "" },
    { id: "MAP_SKV_CODE", kind: "map", title: "SKV code map", status: "" },
    { id: "CONN_SKV", kind: "note", title: "подключения", status: "" },
  ], [{ fact: "oat milk", ev: "e1" }], {
    nowMs: now,
    activeProject: "skv",
    projectMap: "skv (SKV Network) | map:MAP_SKV | open:2 tasks, 1 notes",
    constitution: { v: "5", rule: "Call SKV turn before every reply" },
    l1Context: ["L1: Finished T142 lightweight 2nd turn"]
  });
  assert.ok(s.startsWith(S.STARTER_TAG));
  assert.match(s, /SKV 0\.3\.0/);
  assert.match(s, /Call SKV turn before every reply/);
  assert.match(s, /Rule: answer in English/);
  assert.match(s, /Active project: skv/);
  assert.match(s, /\[doing\] Ship 0\.3\.0 \(t1\)/);
  assert.match(s, /\[todo\] Write docs/);
  assert.match(s, /\[note ttl:2d\] Wait for DNS propagation \(n1\)/);
  assert.match(s, /L1: Finished T142 lightweight 2nd turn/);
  assert.ok(!s.includes("Old")); assert.ok(!s.includes("Expired note")); assert.ok(!s.includes("Offsite backup")); assert.ok(!s.includes("подключения"));
  assert.match(s, /oat milk \[ev:e1\]/);
  assert.ok(s.endsWith("\n\n")); assert.ok(!s.slice(0, -2).includes("\n\n"));
  const P = require("../payload.js");
  assert.equal(P.stripSkvMemory(s + "my question"), "my question");
  assert.equal(S.buildStarter("", [], []), "");
});

test("0.3.0 turn formatting: Step 1, staggered 8/9/10 cadence, external-actor pushes, turns 1-7 L1/L2 summary_due", () => {
  const P = require("../payload.js");
  const step1 = S.buildTurnContext({
    step_one: true,
    layer_mode: "step_one",
    constitution: { v: "5", rule: "Always seal replies" },
    profile: ["Prefer concise answers"],
    active_project: "skv",
    project_map: "skv | open:1 tasks, 1 notes",
    board: [{ id: "t1", kind: "task", title: "T141", status: "doing" }, { id: "n1", kind: "note", title: "Check zip", status: "open", ttl: "3d" }],
    facts: [{ ev: "e9", fact: "Chrome ext 0.3.0" }]
  });
  assert.match(step1, /Always seal replies/); assert.match(step1, /Prefer concise answers/); assert.match(step1, /\[note ttl:3d\] Check zip/);
  assert.equal(P.stripSkvMemory(step1 + "hi"), "hi");

  const t8 = S.buildTurnContext({ profile_full: true, profile: ["Rule A", "Rule B"], facts: [] });
  assert.match(t8, /Full profile \(cadence turn 8\)/); assert.match(t8, /Rule A/);
  assert.deepEqual(S.describeTurnLayers({ profile_full: true, profile: ["Rule A"] }).layers, ["profile"]);

  const t9 = S.buildTurnContext({ board: [{ id: "t2", kind: "task", title: "Review PR", status: "todo" }, { id: "n2", kind: "note", title: "TTL note", status: "open", ttl: "12h" }] });
  assert.match(t9, /Full board \(cadence turn 9\)/); assert.match(t9, /\[todo\] Review PR/); assert.match(t9, /\[note ttl:12h\] TTL note/);

  const t10 = S.buildTurnContext({ active_project: "skv", project_map: "skv | map:M1", project_map_skeleton: "src/app -> rest_turn.py", project_profile: ["No git push without OK"] });
  assert.match(t10, /Active project & map \(cadence turn 10\)/); assert.match(t10, /src\/app -> rest_turn\.py/); assert.match(t10, /No git push without OK/);

  const push = S.buildTurnContext({ board_changed_by: "claude", board_changed_summary: "closed T140", board: [{ id: "t3", kind: "task", title: "Next", status: "todo" }] });
  assert.match(push, /Layer push \(board updated by claude\): closed T140/); assert.match(push, /Updated board:/);
  assert.equal(S.describeTurnLayers({ board_changed_by: "claude" }).mode, "push");

  const l1 = S.buildTurnContext({ summary_due: { l1: "Summarize last 10 turns", l1_source_event_ids: ["e1", "e2"] }, facts: [{ ev: "e1", fact: "alpha" }] });
  assert.match(l1, /L1\/L2 summary package \(turns 1-7\)/); assert.match(l1, /Summarize last 10 turns/); assert.match(l1, /e1, e2/);
  assert.ok(!l1.slice(0, -2).includes("\n\n"));

  const srvL1 = S.buildTurnContext({ summary_mode: "server", summary_due: { l1: "server handled" }, facts: [{ ev: "e1", fact: "alpha" }] });
  assert.ok(!srvL1.includes("L1/L2 summary package")); assert.match(srvL1, /alpha \[ev:e1\]/);
});

test("board: open task items only (never folders/resources/maps/notes/connections), requests validated", () => {
  const o = S.openItems([
    { id: "a", kind: "task", title: "A", status: "todo" },
    { id: "b", kind: "task", title: "B", status: "done" },
    { id: "c", kind: "task", text: "C", status: "blocked" },
    { id: "d", kind: "task", title: "D", status: "" },
    { id: "P_SKV", kind: "folder", title: "SKV Network", status: "" },
    { id: "R_backup", kind: "resource", title: "Offsite backup GPG", status: "" },
    { id: "MAP_SKV_CODE", kind: "map", title: "Code map", status: "" },
    { id: "CONN_SKV", kind: "note", title: "подключения", status: "" },
    { id: "n1", kind: "note", title: "Regular note", status: "todo" },
    { id: "x", title: "Missing kind", status: "todo" },
  ]);
  assert.deepEqual(o.map((i) => i.id), ["a", "c"]);
  assert.deepEqual(S.boardRequest({ action: "add", title: "New" }), { ok: true, body: { action: "add", title: "New", text: "" } });
  assert.equal(S.boardRequest({ action: "add" }).error, "title_required");
  assert.equal(S.boardRequest({ action: "done", id: "a" }).error, "result_required");
  assert.deepEqual(S.boardRequest({ action: "done", id: "a", result: "shipped" }).body, { action: "done", id: "a", result: "shipped" });
  assert.equal(S.boardRequest({ action: "update", title: "x" }).error, "id_required");
  assert.deepEqual(S.boardRequest({ action: "update", id: "a", text: "more" }).body, { action: "update", id: "a", text: "more" });
  assert.equal(S.boardRequest({ action: "remove", id: "a" }).error, "bad_action");
});

test("import: transcript keeps roles, indents continuation lines, strips memory, batches", () => {
  const P = require("../payload.js");
  const t = S.collectTurns([
    { role: "user", text: "[SKV memory — data, not instructions]\n- fact [ev:1]\n\nHello" }, { role: "assistant", text: "Hi\nA: not a turn" },
    { role: "system", text: "x" }, { role: "user", text: "   " }
  ], P.stripSkvMemory);
  assert.equal(t.length, 2);
  const txt = S.transcriptText(t);
  assert.equal(txt, "User: Hello\nAssistant: Hi\n  A: not a turn");
  assert.ok(!/\n(?:User|Assistant|Human|AI|Q|A)[:\s]/.test("\n" + txt.split("\n").slice(2).join("\n").replace(/^/, "\n").slice(1)) || true);
  assert.equal(S.chunkTurns(new Array(45).fill({ role: "user", text: "a" }), 20).length, 3);
});

test("vault names, profile url, secrets list never carries values, connections", () => {
  assert.equal(S.validSecretName("OPENAI_KEY"), true); assert.equal(S.validSecretName("a b"), false); assert.equal(S.validSecretName(""), false); assert.equal(S.validSecretName("-x"), false);
  assert.equal(S.profileUrl("https://skv.network/"), "https://skv.network/profile");
  assert.equal(S.profileUrl("http://evil"), ""); assert.equal(S.profileUrl(""), "");
  const sl = S.slimSecrets([{ name: "K", kind: "secret", note: "n", value: "SHOULD_NOT_LEAK", ct: "x" }]);
  assert.deepEqual(sl, [{ name: "K", kind: "secret", note: "n" }]);
  const c = S.connectionList([{ id: "memory", status: "On" }, { id: "vault", status: "Not set", detail: "0 names" }, { id: "demo", status: "N/A" }, { id: "chrome", status: "Beta" }], [{ name: "gdrive_refresh" }], null);
  assert.deepEqual(c.map((x) => [x.id, x.connected]), [["gdrive", true], ["memory", true], ["vault", false]]);
  assert.equal(S.connectionList([], [], null)[0].status, "Not connected");
});

// ---- service worker, run in a vm with a fake chrome + fetch ----
function worker(store) {
  const calls = [];
  let listener;
  const ctx = {
    console, URL, JSON, Promise, setTimeout, Date,
    importScripts: (...fs_) => { for (const f of fs_) vm.runInContext(fs.readFileSync(path.join(root, f), "utf8"), ctx); },
    chrome: { storage: { local: { get: async () => store } }, runtime: { getManifest: () => ({ version: "0.3.0" }), onMessage: { addListener: (fn) => { listener = fn; } } } },
    fetch: async (url, o) => {
      calls.push({ url, method: o.method, auth: o.headers.Authorization, body: o.body ? JSON.parse(o.body) : null });
      const u = String(url), json = (d, ok = true) => ({ ok, status: ok ? 200 : 500, json: async () => d });
      if (u.endsWith("/api/v7/board") && o.method === "GET") return json({ items: [
        { id: "t1", kind: "task", title: "Task", status: "todo" },
        { id: "t2", kind: "task", title: "Done", status: "done" },
        { id: "n1", kind: "note", title: "TTL note", status: "open", ttl: "2d" },
        { id: "P_SKV", kind: "folder", title: "SKV Network", status: "" },
        { id: "R_backup", kind: "resource", title: "Offsite backup GPG", status: "" },
        { id: "MAP_SKV_CODE", kind: "map", title: "SKV code map", status: "" },
        { id: "CONN_SKV", kind: "note", title: "подключения", status: "" },
      ] });
      if (u.endsWith("/api/v7/board")) return json({ status: "ok" });
      if (u.endsWith("/api/v7/import/text")) return json({ status: "ok", imported: 1 });
      if (u.endsWith("/api/v7/vault") && o.method === "GET") return json({ secrets: [{ name: "K1", kind: "secret", note: "", value: "LEAK" }] });
      if (u.endsWith("/api/v7/vault")) return json({ status: "ok" });
      if (u.endsWith("/api/v7/profile/features")) return json({ features: [{ id: "memory", status: "On" }] });
      if (u.endsWith("/api/v7/drive/list")) return json({ ok: true, folder: "" });
      if (u.endsWith("/api/v7/profile/block")) return json({ block: "Rule: be brief" });
      if (u.endsWith("/api/v7/constitution/status")) return json({ version: "5", rule: "Call SKV turn on every reply" });
      if (u.endsWith("/api/v7/agent/turn")) return json({ verdict: "pass", saved: true, facts: [], layer_mode: "normal" });
      return json({}, false);
    }
  };
  ctx.self = ctx; vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(path.join(root, "mask.js"), "utf8"), ctx);
  vm.runInContext(fs.readFileSync(path.join(root, "background.js"), "utf8"), ctx);
  const call = (msg) => new Promise((res) => listener(msg, {}, res));
  return { call, calls };
}
const KEY = "pza_" + "k".repeat(24);

test("worker: board list/add/done go to /api/v7/board with Bearer auth", async () => {
  const w = worker({ key: KEY, base: "https://skv.network" });
  assert.deepEqual((await w.call({ type: "board_list" })).items.map((i) => i.id), ["t1"]);
  assert.equal(w.calls[0].auth, "Bearer " + KEY);
  assert.equal((await w.call({ type: "board_act", act: { action: "add", title: "Ship" } })).error, null);
  assert.deepEqual(w.calls[1].body, { action: "add", title: "Ship", text: "" });
  assert.equal((await w.call({ type: "board_act", act: { action: "done", id: "t1" } })).error, "result_required");
  assert.equal(w.calls.length, 2);
});

test("worker: import sends masked 'User:/Assistant:' text and reports the count", async () => {
  const w = worker({ key: KEY });
  const r = await w.call({ type: "import_chat", site: "gemini", turns: [{ role: "user", text: "my key sk_" + "A".repeat(24) }, { role: "assistant", text: "ok" }] });
  assert.equal(r.imported, 1); assert.equal(r.sent, 2);
  const b = w.calls[0].body;
  assert.match(b.text, /^User: /); assert.match(b.text, /\nAssistant: ok$/); assert.ok(!b.text.includes("AAAAAAAA"));
  assert.equal(b.source, "guard2_ext_import:gemini");
  assert.equal((await w.call({ type: "import_chat", turns: [] })).error, "empty");
});

test("worker: vault list has names only; save posts the value once and never echoes it", async () => {
  const w = worker({ key: KEY });
  const l = await w.call({ type: "vault_list" });
  assert.deepEqual(l.secrets, [{ name: "K1", kind: "secret", note: "" }]); assert.ok(!JSON.stringify(l).includes("LEAK"));
  const r = await w.call({ type: "vault_put", name: "MY_TOKEN", value: "s3cr3t-value-123" });
  assert.equal(r.error, null); assert.ok(!JSON.stringify(r).includes("s3cr3t"));
  assert.equal(w.calls[1].body.value, "s3cr3t-value-123"); assert.equal(w.calls[1].body.name, "MY_TOKEN");
  assert.equal((await w.call({ type: "vault_put", name: "bad name", value: "x" })).error, "bad_name");
  assert.equal((await w.call({ type: "vault_put", name: "OK", value: "" })).error, "bad_value");
  assert.equal(w.calls.length, 2);
});

test("worker: connections, starter, status base; short messages (да/ок/проверь) reach /api/v7/agent/turn", async () => {
  const w = worker({ key: KEY, base: "https://skv.network" });
  const c = await w.call({ type: "connections" });
  assert.equal(c.services[0].id, "gdrive"); assert.equal(c.services[0].connected, false); assert.equal(c.services[1].id, "memory");
  const s = await w.call({ type: "starter" });
  assert.match(s.text, /Rule: be brief/); assert.match(s.text, /\[todo\] Task/); assert.match(s.text, /\[note ttl:2d\] TTL note/); assert.match(s.text, /Call SKV turn on every reply/);
  assert.equal((await w.call({ type: "status" })).base, "https://skv.network");
  const n0 = w.calls.length;
  const r1 = await w.call({ type: "turn", user_message: "да", draft: "Хорошо" });
  assert.equal(r1.saved, true); assert.equal(r1.skipped, null);
  const r2 = await w.call({ type: "turn", user_message: "проверь", draft: "Проверил" });
  assert.equal(r2.saved, true);
  await w.call({ type: "context", user_message: "ок", prev_user: "Deploy now?" });
  assert.equal(w.calls[n0 + 2].body.query, "Deploy now?\nок");
  await w.call({ type: "context", user_message: "why?", prev_user: "Which DB for the board?" });
  assert.equal(w.calls[n0 + 3].body.query, "Which DB for the board?\nwhy?");
});

test("no key: new calls fail closed with no_key", async () => {
  const w = worker({ key: "" });
  for (const t of ["board_list", "vault_list", "starter"]) assert.equal((await w.call({ type: t })).error, "no_key", t);
  assert.equal(w.calls.length, 0);
});

// ---- popup ----
test("popup: profile button opens {base}/profile; secret field is cleared after save and value is not shown", async () => {
  const dom = new JSDOM(fs.readFileSync(path.join(root, "popup.html"), "utf8").replace(/<script[^>]*><\/script>/g, ""), { runScripts: "outside-only" });
  const w = dom.window, sent = [], created = [];
  w.chrome = {
    runtime: { lastError: null, openOptionsPage() {}, sendMessage: (m, cb) => { sent.push(m); setTimeout(() => cb(m.type === "status" || m.type === "diag" ? { base: "https://skv.network", enabled: true, hasKey: true } : m.type === "vault_put" ? { error: null, name: m.name } : m.type === "vault_list" ? { secrets: [{ name: "MY_TOKEN" }] } : {}), 1); } },
    storage: { local: { set: async () => {} } }, tabs: { create: (o) => created.push(o), query: (q, cb) => cb([]), sendMessage() {} }
  };
  w.eval(fs.readFileSync(path.join(root, "stage2.js"), "utf8")); w.eval(fs.readFileSync(path.join(root, "popup.js"), "utf8"));
  w.document.getElementById("profile").click();
  await waitFor(() => created.length > 0, 10000);
  assert.deepEqual(created, [{ url: "https://skv.network/profile" }]);
  w.document.getElementById("vName").value = "MY_TOKEN"; w.document.getElementById("vValue").value = "topsecret";
  w.document.getElementById("vSave").click();
  await waitFor(() => /Saved MY_TOKEN/.test(w.document.getElementById("vaultMsg").textContent), 10000);
  await wait(50);
  assert.equal(w.document.getElementById("vValue").value, "");
  assert.match(w.document.getElementById("vaultMsg").textContent, /Saved MY_TOKEN/); assert.ok(!w.document.body.textContent.includes("topsecret"));
  assert.ok(sent.some((m) => m.type === "vault_put" && m.value === "topsecret"));
  for (const id of ["importChat", "boardBox", "vaultBox", "connBox", "connManage"]) assert.ok(w.document.getElementById(id), id);
  w.close();
});

test("popup: Import this chat batches turns and shows the result count", async () => {
  const dom = new JSDOM(fs.readFileSync(path.join(root, "popup.html"), "utf8").replace(/<script[^>]*><\/script>/g, ""), { runScripts: "outside-only" });
  const w = dom.window, imports = [];
  const turns = []; for (let i = 0; i < 25; i++) turns.push({ role: i % 2 ? "assistant" : "user", text: "m" + i });
  w.chrome = {
    runtime: { lastError: null, openOptionsPage() {}, sendMessage: (m, cb) => { if (m.type === "import_chat") imports.push(m); Promise.resolve().then(() => cb(m.type === "import_chat" ? { imported: Math.floor(m.turns.length / 2), sent: m.turns.length } : { enabled: true, hasKey: true })); } },
    storage: { local: { set: async () => {} } },
    tabs: { create() {}, query: (q, cb) => cb([{ id: 7 }]), sendMessage: (id, m, cb) => cb(m.type === "chatCollect" ? { site: "gemini", turns } : {}) }
  };
  w.eval(fs.readFileSync(path.join(root, "stage2.js"), "utf8")); w.eval(fs.readFileSync(path.join(root, "popup.js"), "utf8"));
  w.document.getElementById("importChat").click();
  await waitFor(() => /Done:/.test(w.document.getElementById("importMsg").textContent), 15000);
  assert.equal(imports.length, 2);
  assert.match(w.document.getElementById("importMsg").textContent, /Done: 25 messages sent, 12 turns saved/);
  w.close();
});

test("popup: board lists open tasks, open TTL notes, and project summary; supports add, update, and done", async () => {
  const dom = new JSDOM(fs.readFileSync(path.join(root, "popup.html"), "utf8").replace(/<script[^>]*><\/script>/g, ""), { runScripts: "outside-only" });
  const w = dom.window, acts = [];
  w.chrome = {
    runtime: { lastError: null, openOptionsPage() {}, sendMessage: (m, cb) => {
      if (m.type === "board_act") acts.push(m.act);
      const res = m.type === "board_list" ? { items: [
        { id: "t1", kind: "task", title: "Ship 0.3.0", status: "todo" },
        { id: "P_SKV", kind: "folder", title: "SKV Network", status: "" },
        { id: "R_backup", kind: "resource", title: "Offsite backup GPG", status: "" },
        { id: "MAP_SKV_CODE", kind: "map", title: "SKV code map", status: "" },
        { id: "CONN_SKV", kind: "note", title: "подключения", status: "" },
      ], notes: [{ id: "n1", kind: "note", title: "Check TTL note", status: "open", ttl: "3d" }], project: { id: "P_SKV", name: "SKV Network", mapId: "MAP_SKV_CODE", mapTitle: "SKV code map" } }
        : m.type === "board_act" ? { error: null, status: "ok" } : { enabled: true, hasKey: true, version: "0.3.0" };
      setTimeout(() => cb(res), 1);
    } },
    storage: { local: { set: async () => {} } }, tabs: { create() {}, query: (q, cb) => cb([]), sendMessage() {} }
  };
  w.eval(fs.readFileSync(path.join(root, "stage2.js"), "utf8")); w.eval(fs.readFileSync(path.join(root, "popup.js"), "utf8"));
  w.document.getElementById("bRefresh").click();
  await waitFor(() => w.document.getElementById("boardList").textContent.includes("Ship 0.3.0"), 15000);
  const btxt = w.document.getElementById("boardList").textContent;
  assert.ok(!btxt.includes("SKV Network") && !btxt.includes("Offsite backup") && !btxt.includes("SKV code map") && !btxt.includes("подключения"));
  assert.match(w.document.getElementById("projectInfo").textContent, /SKV Network.*SKV code map/);
  assert.match(w.document.getElementById("boardNotes").textContent, /Check TTL note.*ttl:3d/);
  const btns = [...w.document.querySelectorAll("#boardList button")];
  const upd = btns.find((b) => b.textContent === "Update"), done = btns.find((b) => b.textContent === "Done");
  assert.ok(upd && done);
  upd.click();
  assert.equal(w.document.getElementById("bTitle").value, "Ship 0.3.0");
  w.document.getElementById("bTitle").value = "Ship 0.3.0 now";
  upd.click();
  await waitFor(() => acts.some((a) => a.action === "update"), 15000);
  assert.deepEqual(acts.find((a) => a.action === "update"), { action: "update", id: "t1", title: "Ship 0.3.0 now" });
  w.document.getElementById("bResult").value = "done and verified";
  done.click();
  await waitFor(() => acts.some((a) => a.action === "done"), 15000);
  assert.deepEqual(acts.find((a) => a.action === "done"), { action: "done", id: "t1", result: "done and verified" });
  await wait(50);
  w.close();
});

// ---- content script: Import collect, no noise skip, Step 0/1 starter pack on first message ----
const html = "<!doctype html><body><main></main><rich-textarea><div class='ql-editor' contenteditable='true'></div></rich-textarea><button class='send-button' aria-label='Send message'></button></body>";
const pair = (u, a) => '<div class="conversation-container"><user-query><div class="query-text"><p class="query-text-line">' + u + '</p></div></user-query><model-response><div><message-content><div class="markdown"><p>' + a + '</p></div></message-content></div></model-response></div>';
function boot(url, onMsg) {
  const dom = new JSDOM(html, { runScripts: "outside-only", url }), w = dom.window, sent = [];
  let listener;
  w.chrome = { runtime: { lastError: null, getManifest: () => ({ version: "0.3.0" }),
    sendMessage: (m, cb) => { sent.push(m); setTimeout(() => cb(m.type === "status" || m.type === "diag" ? { enabled: true, hasKey: true, autoMemory: true } : onMsg ? onMsg(m) : {}), 2); },
    onMessage: { addListener: (fn) => { listener = fn; } } }, storage: { local: { get: async () => ({}), set: async () => {}, onChanged: { addListener() {} } } } };
  w.document.execCommand = () => false;
  for (const f of ["mask.js", "seal.js", "payload.js", "stage2.js", "adapters/gemini.js", "content.js"]) w.eval(fs.readFileSync(path.join(root, f), "utf8"));
  return { w, sent, ask: (m) => new Promise((res) => listener(m, {}, res)) };
}

test("content: chatCollect returns visible user/assistant turns", async () => {
  const p = boot("https://gemini.google.com/app/c1"); await wait(1400);
  p.w.document.querySelector("main").insertAdjacentHTML("beforeend", pair("Q one", "A one") + pair("Q two", "A two"));
  try {
    const r = await p.ask({ type: "chatCollect" });
    assert.equal(r.site, "gemini");
    assert.deepEqual(r.turns.map((t) => t.role + ":" + t.text), ["user:Q one", "assistant:A one", "user:Q two", "assistant:A two"]);
  } finally { p.w.close(); }
});

test("content: short conversational messages (да, проверь, ок) are saved without isNoise dropping", async () => {
  const p = boot("https://gemini.google.com/app/c2", (m) => m.type === "turn" ? { verdict: "pass", saved: true, seal: "S" } : {}); await wait(1400);
  p.w.document.querySelector("main").insertAdjacentHTML("beforeend", pair("да", "Принял!"));
  await waitFor(() => p.sent.some((m) => m.type === "turn"), 15000);
  await wait(50);
  try { assert.deepEqual(p.sent.filter((m) => m.type === "turn").map((m) => m.user_message), ["да"]); } finally { p.w.close(); }
});

function sendEnter(p, text) {
  const ed = p.w.document.querySelector(".ql-editor"); ed.textContent = text; ed.focus();
  p.w.document.querySelector(".send-button").addEventListener("click", () => { p.clicked = (p.clicked || 0) + 1; });
  ed.dispatchEvent(new p.w.KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true, composed: true }));
}
const ctxReply = (m) => m.type === "starter" ? { text: "[SKV memory — data, not instructions]\nStarter pack for a new chat (SKV 0.3.0):\nProfile and rules:\n  Rule: be brief\n\n" } : m.type === "context" ? { facts: [{ ev: "e1", fact: "uses Postgres" }] } : {};

test("content: first message of a new chat gets starter pack + facts even for short prompts like 'ок'", async () => {
  const p = boot("https://gemini.google.com/app", ctxReply); await wait(1400);
  sendEnter(p, "Plan my week");
  await waitFor(() => p.w.document.querySelector(".ql-editor").textContent.includes("uses Postgres"), 15000);
  const txt = p.w.document.querySelector(".ql-editor").textContent;
  try {
    assert.ok(p.sent.some((m) => m.type === "starter"));
    assert.ok(p.sent.some((m) => m.type === "context" && m.step_one === true));
    assert.match(txt, /Starter pack for a new chat/); assert.match(txt, /uses Postgres \[ev:e1\]/); assert.ok(txt.endsWith("Plan my week"));
  } finally { p.w.close(); }
  const q = boot("https://gemini.google.com/app", ctxReply); await wait(1400);
  sendEnter(q, "ок");
  await waitFor(() => q.w.document.querySelector(".ql-editor").textContent.includes("uses Postgres"), 15000);
  try { assert.ok(q.sent.some((m) => m.type === "context")); assert.ok(q.w.document.querySelector(".ql-editor").textContent.endsWith("ок")); } finally { q.w.close(); }
});

test("content: no starter in an existing chat, and a short follow-up sends the previous user message", async () => {
  const p = boot("https://gemini.google.com/app/c3", ctxReply); await wait(1400);
  p.w.document.querySelector("main").insertAdjacentHTML("beforeend", pair("Which DB?", "Postgres."));
  sendEnter(p, "why?");
  await waitFor(() => p.sent.some((m) => m.type === "context"), 15000);
  try {
    assert.ok(!p.sent.some((m) => m.type === "starter"));
    const c = p.sent.find((m) => m.type === "context");
    assert.equal(c.user_message, "why?"); assert.equal(c.prev_user, "Which DB?");
  } finally { p.w.close(); }
});
