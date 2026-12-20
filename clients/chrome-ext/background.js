// Service worker: the only place that knows the SKV key and talks to the server.
importScripts("mask.js", "payload.js", "stage2.js");
const DEFAULTS = { base: "https://skv.network", enabled: true, key: "", autoMemory: true };
async function cfg() { return Object.assign({}, DEFAULTS, await chrome.storage.local.get(["base", "enabled", "key", "autoMemory"])); }

let lastErr = null, lastOk = null;
// Diagnostic timestamps in the user's zone (Moscow), labelled.
const mskTime = () => new Date().toLocaleTimeString("ru-RU", { timeZone: "Europe/Moscow", hour12: false }) + " MSK";
async function api(path, body, method) {
  const c = await cfg();
  if (!c.key) return { error: "no_key", message: "Set your SKV key in the extension options." };
  const r = await fetch(c.base.replace(/\/+$/, "") + path, {
    method: method || (body ? "POST" : "GET"),
    headers: Object.assign({ Authorization: "Bearer " + c.key }, body ? { "Content-Type": "application/json" } : {}),
    body: body ? JSON.stringify(body) : undefined,
    credentials: "omit"
  });
  let data; try { data = await r.json(); } catch (e) { data = { error: "bad_json" }; }
  if (!r.ok) data = Object.assign({ error: "http_" + r.status }, data);
  lastErr = data.error ? (data.error + (data.message || data.detail ? ": " + String(data.message || data.detail).slice(0, 120) : "")) + " @" + mskTime() : lastErr;
  lastOk = data.error ? lastOk : path + " ok @" + mskTime();
  return data;
}
const S2 = self.SKVStage2;
const m = (s) => self.SKVMask.maskSecrets(String(s || "")).slice(0, 20000);
function turnUser(raw) {
  const stripped = self.SKVPayload && self.SKVPayload.stripSkvMemory ? self.SKVPayload.stripSkvMemory(raw) : String(raw || "");
  return m(stripped);
}
function withSession(body, msg) {
  const sid = String(msg && msg.session_id || "").trim();
  if (sid) body.session_id = sid.slice(0, 200);
  return body;
}
// Only fields the page needs. The key never goes back to the content script.
function slim(d) {
  return {
    error: d.error || null, message: d.message || d.detail || null,
    verdict: d.verdict || null, seal: d.seal || null, saved: !!d.saved, event_id: d.event_id || null,
    summary_mode: d.summary_mode || null,   // duties/self_check/summary_due are agent-only: not passed to the page
    seal_warning: d.seal_warning || null,
    invalid_ids: (d.invalid_ids || []).slice(0, 5).map(String), unknown_ids: (d.unknown_ids || []).slice(0, 5).map(String),
    profile_errors: d.profile_errors ? true : false,
    skipped: d.skipped || null,
    facts: (d.facts || []).slice(0, 8).map((f) => ({ ev: f.ev, fact: m(f.fact).slice(0, 300), time: f.time || null }))
  };
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  (async () => {
    const c = await cfg();
    if (msg.type === "diag") return reply({ lastErr, lastOk, enabled: c.enabled, hasKey: !!c.key, autoMemory: c.autoMemory !== false, version: chrome.runtime.getManifest().version });
    if (msg.type === "status") return reply({ base: c.base, enabled: c.enabled, hasKey: !!c.key, autoMemory: c.autoMemory !== false, version: chrome.runtime.getManifest().version });
    if (!c.enabled) return reply({ error: "off" });
    if (msg.type === "turn") {
      if (S2.isNoise(turnUser(msg.user_message))) return reply({ error: null, saved: false, skipped: "noise" });
      return reply(slim(await api("/api/v7/agent/turn", withSession({ user_message: turnUser(msg.user_message), draft: m(msg.draft), source: "guard2_ext:" + (msg.site || "") }, msg))));
    }
    if (msg.type === "context") {
      if (S2.isNoise(turnUser(msg.user_message))) return reply({ error: null, facts: [], skipped: "noise" });
      const q = S2.contextQuery(turnUser(msg.user_message), turnUser(msg.prev_user));
      return reply(slim(await api("/api/v7/agent/turn", withSession({ user_message: q, query: q }, msg))));
    }
    // ---- 0.2.0 Stage 2A: board, import, vault, connections, starter pack ----
    if (msg.type === "board_list") {
      const d = await api("/api/v7/board");
      return reply(d.error ? { error: d.error, message: d.message || d.detail || null } : { items: S2.openItems(d.items, 30) });
    }
    if (msg.type === "board_act") {
      const r = S2.boardRequest(msg.act);
      if (!r.ok) return reply({ error: r.error });
      const body = Object.assign({}, r.body);
      for (const k of ["title", "text", "result"]) if (body[k]) body[k] = m(body[k]);
      const d = await api("/api/v7/board", body);
      return reply({ error: d.error || null, message: d.message || d.detail || null, status: d.status || null });
    }
    if (msg.type === "import_chat") {
      const turns = S2.collectTurns(msg.turns, (t) => turnUser(t));
      if (!turns.length) return reply({ error: "empty", message: "No messages to import." });
      const text = self.SKVMask.maskSecrets(S2.transcriptText(turns)).slice(0, 200000);
      const d = await api("/api/v7/import/text", { text, source: "guard2_ext_import:" + String(msg.site || "").slice(0, 40) });
      return reply({ error: d.error || null, message: d.message || d.detail || null, imported: Number(d.imported || 0), sent: turns.length });
    }
    if (msg.type === "vault_list") {
      const d = await api("/api/v7/vault");
      return reply(d.error ? { error: d.error, message: d.message || d.detail || null } : { secrets: S2.slimSecrets(d.secrets) });
    }
    if (msg.type === "vault_put") {
      if (!S2.validSecretName(msg.name)) return reply({ error: "bad_name", message: "Name: letters, digits, _ . - (max 64)." });
      const value = String(msg.value || "");
      if (!value || value.length > 16384) return reply({ error: "bad_value", message: "Value: 1-16384 chars." });
      const d = await api("/api/v7/vault", { name: msg.name, value, kind: "secret", note: String(msg.note || "").slice(0, 200) });
      return reply({ error: d.error || null, message: d.message || d.detail || null, name: msg.name });   // never echo the value
    }
    if (msg.type === "connections") {
      const [f, v, dr] = await Promise.all([api("/api/v7/profile/features"), api("/api/v7/vault"), api("/api/v7/drive/list")]);
      if (f.error && v.error) return reply({ error: f.error, message: f.message || f.detail || null });
      return reply({ services: S2.connectionList(f.features, v.secrets, dr) });
    }
    if (msg.type === "starter") {
      const [p, b] = await Promise.all([api("/api/v7/profile/block"), api("/api/v7/board")]);
      if (p.error && b.error) return reply({ error: p.error, message: p.message || p.detail || null });
      return reply({ text: m(S2.buildStarter(p.block, b.items, [])) });
    }
    if (msg.type === "install") {
      if (msg.user_confirmed !== true) return reply({ error: "consent_required" });
      const d = await api("/api/v7/constitution/install", { user_confirmed: true });
      return reply({ error: d.error || null, message: d.message || d.status || d.detail || "done" });
    }
    reply({ error: "unknown" });
  })().catch((e) => { lastErr = "network: " + String(e && e.message || e) + " @" + mskTime(); reply({ error: "network", message: String(e && e.message || e) }); });
  return true;
});
// 0.1.6: the toolbar button opens popup.html (on/off + status); settings stay in Options.
