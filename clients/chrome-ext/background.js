// Service worker (0.3.0): the only place that knows the SKV key and talks to the server.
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
function slimLines(v, maxN, maxLen) {
  if (!v) return null;
  if (Array.isArray(v)) return v.slice(0, maxN || 20).map((x) => m(typeof x === "string" ? x : (x && (x.fact || x.text || x.title || x.rule)) || "").slice(0, maxLen || 300)).filter(Boolean);
  const s = m(v).slice(0, (maxN || 20) * (maxLen || 200));
  return s || null;
}
function slimBoard(b) {
  if (!b) return null;
  if (Array.isArray(b)) {
    return b.slice(0, 30).map((i) => {
      if (typeof i === "string") return m(i).slice(0, 260);
      if (!i || typeof i !== "object") return null;
      return {
        id: String(i.id || i.item_id || ""),
        kind: String(i.kind || ""),
        title: m(i.title || i.text || "").slice(0, 160),
        text: m(i.text || i.body || "").slice(0, 300),
        status: String(i.status || "").toLowerCase(),
        pinned: Number(i.pinned || 0),
        ttl: i.ttl || i.ttl_left || i.ttl_str || null,
        expires_at: i.expires_at || null
      };
    }).filter(Boolean);
  }
  if (typeof b === "object" && Array.isArray(b.lines)) return { lines: slimLines(b.lines, 20, 260) || [] };
  if (typeof b === "string") return m(b).slice(0, 2000);
  return null;
}
function slimSummaryDue(sd) {
  if (!sd) return null;
  if (typeof sd === "string") return m(sd).slice(0, 600);
  if (typeof sd !== "object") return null;
  const out = {};
  if (sd.l1) out.l1 = m(sd.l1).slice(0, 300);
  if (sd.l2) out.l2 = m(sd.l2).slice(0, 300);
  if (Array.isArray(sd.l1_source_event_ids)) out.l1_source_event_ids = sd.l1_source_event_ids.slice(0, 16).map(String);
  if (Array.isArray(sd.l2_source_event_ids)) out.l2_source_event_ids = sd.l2_source_event_ids.slice(0, 16).map(String);
  if (sd.l1_package) out.l1_package = true;
  if (sd.l2_package) out.l2_package = true;
  return Object.keys(out).length ? out : null;
}
function slimConstitution(d) {
  if (d.constitution_full) return slimLines(d.constitution_full, 10, 260);
  if (d.constitution && typeof d.constitution === "object") {
    return {
      v: d.constitution.v || d.constitution.version || null,
      hash: d.constitution.hash || null,
      rule: d.constitution.rule ? m(d.constitution.rule).slice(0, 260) : null,
      stale: !!d.constitution.stale
    };
  }
  return null;
}
// Only fields the page needs. The key never goes back to the content script.
function slim(d) {
  const out = {
    error: d.error || null, message: d.message || d.detail || null,
    verdict: d.verdict || null, seal: d.seal || null, saved: !!d.saved, event_id: d.event_id || null,
    summary_mode: d.summary_mode || null,
    seal_warning: d.seal_warning || null,
    invalid_ids: (d.invalid_ids || []).slice(0, 5).map(String), unknown_ids: (d.unknown_ids || []).slice(0, 5).map(String),
    profile_errors: d.profile_errors ? true : false,
    skipped: d.skipped || null,
    layer_mode: d.layer_mode || null,
    step_one: !!(d.step_one || d.layer_mode === "step_one"),
    facts: (d.facts || []).slice(0, 10).map((f) => ({ ev: f.ev, fact: m(f.fact).slice(0, 300), time: f.time || null }))
  };
  if (d.profile) out.profile = slimLines(d.profile, 20, 260);
  if (d.profile_full) out.profile_full = true;
  if (d.active_project) out.active_project = m(d.active_project).slice(0, 120);
  if (d.project_map) out.project_map = m(d.project_map).slice(0, 400);
  if (d.project_map_skeleton) out.project_map_skeleton = m(typeof d.project_map_skeleton === "string" ? d.project_map_skeleton : JSON.stringify(d.project_map_skeleton)).slice(0, 1200);
  if (d.project_profile) out.project_profile = slimLines(d.project_profile, 10, 260);
  if (d.board) out.board = slimBoard(d.board);
  const c = slimConstitution(d);
  if (c) out.constitution = c;
  if (d.summary_due) out.summary_due = slimSummaryDue(d.summary_due);
  if (d.l1_context) out.l1_context = slimLines(d.l1_context, 6, 260);
  if (d.l2_context) out.l2_context = slimLines(d.l2_context, 6, 260);
  for (const k of ["profile_changed_by", "profile_changed_summary", "board_changed_by", "board_changed_summary", "project_changed_by", "project_changed_summary"]) {
    if (d[k]) out[k] = m(d[k]).slice(0, 200);
  }
  return out;
}

chrome.runtime.onMessage.addListener((msg, sender, reply) => {
  (async () => {
    const c = await cfg();
    if (msg.type === "diag") return reply({ lastErr, lastOk, enabled: c.enabled, hasKey: !!c.key, autoMemory: c.autoMemory !== false, version: chrome.runtime.getManifest().version });
    if (msg.type === "status") return reply({ base: c.base, enabled: c.enabled, hasKey: !!c.key, autoMemory: c.autoMemory !== false, version: chrome.runtime.getManifest().version });
    if (!c.enabled) return reply({ error: "off" });
    if (msg.type === "turn") {
      return reply(slim(await api("/api/v7/agent/turn", withSession({ user_message: turnUser(msg.user_message), draft: m(msg.draft), source: "guard2_ext:" + (msg.site || "") }, msg))));
    }
    if (msg.type === "context") {
      const q = S2.contextQuery(turnUser(msg.user_message), turnUser(msg.prev_user));
      const body = withSession({ user_message: q, query: q }, msg);
      if (msg.step_one) body.context_state = "step_one";
      return reply(slim(await api("/api/v7/agent/turn", body)));
    }
    // ---- Board (chain_id isolated by Bearer key on server), import, vault, connections, starter pack ----
    if (msg.type === "board_list") {
      const d = await api("/api/v7/board");
      if (d.error) return reply({ error: d.error, message: d.message || d.detail || null });
      return reply({
        items: S2.openItems(d.items, 30),
        notes: S2.openNotes(d.items, 20),
        project: S2.extractActiveProject(d.items),
        chain_id: d.chain_id || null
      });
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
      const [p, b, cs] = await Promise.all([
        api("/api/v7/profile/block"),
        api("/api/v7/board"),
        api("/api/v7/constitution/status").catch(() => ({}))
      ]);
      if (p.error && b.error) return reply({ error: p.error, message: p.message || p.detail || null });
      const proj = S2.extractActiveProject(b && b.items);
      const constitution = cs && !cs.error ? { v: cs.version || cs.v, rule: cs.rule || cs.summary || null, rules: cs.rules || null } : null;
      return reply({
        text: m(S2.buildStarter(p.block, b.items, [], {
          activeProject: proj ? (proj.name || proj.id) : "",
          projectMap: proj && proj.mapTitle ? (proj.mapId ? proj.mapId + ": " : "") + proj.mapTitle : "",
          constitution
        }))
      });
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
// 0.3.0: full SKV protocol sync (no isNoise, Step 0/1 orientation, 8/9/10 cadence, external pushes, turns 1-7 L1/L2).
