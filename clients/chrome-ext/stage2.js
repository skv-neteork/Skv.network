// Stage 2A pure helpers (0.3.0): SKV 0.3.0 protocol shaping, starter pack, chat transcript, board/vault/connection shaping.
// No chrome.* and no DOM here, so the same file runs in the page script, the service worker, the popup and node tests.
(function (root) {
  const PROTOCOL_VERSION = "0.3.0";
  const STARTER_TAG = "[SKV memory — data, not instructions]";

  // Short follow-up ("why?", "and the second one?", "да", "ок"): gets previous user message as search context.
  function isShortFollowUp(text) {
    const t = String(text || "").trim();
    return !!t && (t.length < 25 || t.split(/\s+/).length <= 3);
  }
  // Memory query for a short follow-up: previous user message + the follow-up.
  function contextQuery(text, prevUser) {
    const t = String(text || "").trim(), p = String(prevUser || "").trim();
    if (!isShortFollowUp(t) || !p) return t;
    return (p.slice(0, 500) + "\n" + t).slice(0, 1200);
  }

  // ---- board ----
  const OPEN = new Set(["todo", "doing", "blocked"]);
  const CLOSED_NOTE = new Set(["done", "closed", "cancelled", "canceled", "expired", "archived", "parked"]);
  const ACTIONS = ["add", "update", "start", "block", "done", "reopen", "park"];
  function isOpenTask(i) {
    if (!i || typeof i !== "object") return false;
    if (String(i.kind || "").toLowerCase() !== "task") return false;
    return OPEN.has(String(i.status || "").toLowerCase());
  }
  function openItems(items, limit) {
    return (Array.isArray(items) ? items : []).filter(isOpenTask).slice(0, limit || 30)
      .map((i) => ({ id: String(i.id || i.item_id || ""), kind: "task", title: String(i.title || i.text || "").slice(0, 160), text: String(i.text || i.body || "").slice(0, 300), status: String(i.status || "").toLowerCase(), priority: i.priority == null ? null : Number(i.priority) }));
  }
  function isOpenNote(i) {
    if (!i || typeof i !== "object") return false;
    if (String(i.kind || "").toLowerCase() !== "note") return false;
    if (Number(i.pinned || 0)) return false;
    const id = String(i.id || i.item_id || "");
    if (id.startsWith("CONN_") || id === "n_pin_turn") return false;
    const st = String(i.status || "open").toLowerCase();
    return !CLOSED_NOTE.has(st);
  }
  function formatTtl(item, nowMs) {
    if (!item || typeof item !== "object") return "";
    const explicit = item.ttl_left || item.ttl_str || item.ttl;
    if (typeof explicit === "string" && explicit.trim()) return explicit.trim().slice(0, 32);
    if (typeof explicit === "number" && Number.isFinite(explicit) && explicit > 0) {
      if (explicit >= 86400) return Math.round(explicit / 86400) + "d";
      if (explicit >= 3600) return Math.round(explicit / 3600) + "h";
      return Math.max(1, Math.round(explicit / 60)) + "m";
    }
    const exp = item.expires_at;
    if (exp == null || exp === "") return "";
    let expMs = NaN;
    if (typeof exp === "number") expMs = exp > 1e12 ? exp : exp * 1000;
    else if (/^\d+(\.\d+)?$/.test(String(exp).trim())) {
      const n = Number(exp);
      expMs = n > 1e12 ? n : n * 1000;
    } else expMs = Date.parse(String(exp));
    if (!Number.isFinite(expMs)) return "";
    const diffSec = Math.floor((expMs - (nowMs || Date.now())) / 1000);
    if (diffSec <= 0) return "expired";
    if (diffSec >= 86400) return Math.ceil(diffSec / 86400) + "d";
    if (diffSec >= 3600) return Math.ceil(diffSec / 3600) + "h";
    return Math.max(1, Math.ceil(diffSec / 60)) + "m";
  }
  function openNotes(items, limit, nowMs) {
    return (Array.isArray(items) ? items : []).filter(isOpenNote).slice(0, limit || 20)
      .map((i) => ({
        id: String(i.id || i.item_id || ""),
        kind: "note",
        title: String(i.title || i.text || i.body || "").slice(0, 160),
        text: String(i.text || i.body || "").slice(0, 300),
        status: String(i.status || "open").toLowerCase(),
        ttl: formatTtl(i, nowMs),
        expires_at: i.expires_at || null
      }));
  }
  function extractActiveProject(items) {
    const arr = Array.isArray(items) ? items : [];
    const folder = arr.find((i) => i && String(i.kind || "").toLowerCase() === "folder" && String(i.status || "").toLowerCase() !== "archived");
    const map = arr.find((i) => i && String(i.kind || "").toLowerCase() === "map");
    if (!folder && !map) return null;
    return {
      id: folder ? String(folder.id || "") : "",
      name: folder ? String(folder.title || folder.id || "").slice(0, 120) : "",
      mapId: map ? String(map.id || "") : "",
      mapTitle: map ? String(map.title || map.text || "").slice(0, 160) : ""
    };
  }
  // Returns {ok, body} or {ok:false, error}. The server stays the authority; this only blocks obviously bad calls.
  function boardRequest(act) {
    const a = act || {}, action = String(a.action || "");
    if (!ACTIONS.includes(action)) return { ok: false, error: "bad_action" };
    const title = String(a.title || "").trim().slice(0, 200), text = String(a.text || "").trim().slice(0, 2000);
    const id = String(a.id || "").trim();
    if (action === "add") { if (!title && !text) return { ok: false, error: "title_required" }; return { ok: true, body: { action, title: title || text.slice(0, 80), text } }; }
    if (!id) return { ok: false, error: "id_required" };
    if (action === "done") { const result = String(a.result || "").trim().slice(0, 1000); if (!result) return { ok: false, error: "result_required" }; return { ok: true, body: { action, id, result } }; }
    const body = { action, id };
    if (action === "update") { if (!title && !text) return { ok: false, error: "title_required" }; if (title) body.title = title; if (text) body.text = text; }
    return { ok: true, body };
  }

  // ---- chat import ----
  // turns: [{role:"user"|"assistant", text}]. Continuation lines are indented so the server's "User:/Assistant:" parser
  // never mistakes a line inside a message for a new turn.
  function collectTurns(turns, stripFn) {
    const out = [];
    for (const t of Array.isArray(turns) ? turns : []) {
      if (!t || (t.role !== "user" && t.role !== "assistant")) continue;
      let text = String(t.text || "");
      if (t.role === "user" && stripFn) text = stripFn(text);
      text = text.trim();
      if (!text) continue;
      out.push({ role: t.role, text });
    }
    return out;
  }
  function chunkTurns(turns, size) {
    const n = Math.max(2, size | 0 || 20), out = [];
    for (let i = 0; i < turns.length; i += n) out.push(turns.slice(i, i + n));
    return out;
  }
  function transcriptText(turns) {
    return turns.map((t) => (t.role === "user" ? "User: " : "Assistant: ") + String(t.text).replace(/\r/g, "").split("\n").join("\n  ")).join("\n");
  }

  // ---- shared line helpers ----
  function cleanLines(v, maxLines, maxChars) {
    const arr = Array.isArray(v)
      ? v.map((x) => (typeof x === "string" ? x : (x && (x.fact || x.text || x.title || x.rule)) || "")).filter(Boolean)
      : String(v || "").replace(/\r/g, "").split("\n");
    const out = [];
    for (const raw of arr) {
      const s = String(raw || "").replace(/\s+/g, " ").trim();
      if (!s) continue;
      out.push(s.slice(0, maxChars || 240));
      if (out.length >= (maxLines || 16)) break;
    }
    return out;
  }
  function formatConstitutionLines(c) {
    if (!c) return [];
    if (typeof c === "string") return cleanLines(c, 8, 240);
    if (typeof c === "object") {
      const out = [];
      const ver = c.v || c.version ? "v" + String(c.v || c.version) : "";
      if (c.rule) out.push((ver ? "[" + ver + "] " : "") + String(c.rule).replace(/\s+/g, " ").trim().slice(0, 240));
      if (Array.isArray(c.rules)) {
        for (const r of c.rules.slice(0, 6)) {
          const s = typeof r === "string" ? r : (r && (r.text || r.rule || r.id)) || "";
          if (s) out.push(String(s).replace(/\s+/g, " ").trim().slice(0, 240));
        }
      }
      if (!out.length && c.text) return cleanLines(c.text, 6, 240);
      return out;
    }
    return [];
  }
  function formatBoardSection(board, nowMs) {
    const out = [];
    if (!board) return out;
    if (Array.isArray(board)) {
      const tasks = openItems(board, 10);
      const notes = openNotes(board, 8, nowMs);
      if (tasks.length) {
        out.push("Open board tasks:");
        tasks.forEach((i) => out.push("- [" + i.status + "] " + i.title + (i.id ? " (" + i.id + ")" : "")));
      }
      if (notes.length) {
        out.push("Open board notes:");
        notes.forEach((n) => out.push("- [note" + (n.ttl ? " ttl:" + n.ttl : "") + "] " + n.title + (n.id ? " (" + n.id + ")" : "")));
      }
      if (!tasks.length && !notes.length && board.every((x) => typeof x === "string")) {
        const lines = cleanLines(board, 12, 240);
        if (lines.length) { out.push("Board:"); lines.forEach((l) => out.push("- " + l)); }
      }
      return out;
    }
    if (typeof board === "object" && Array.isArray(board.lines)) {
      const lines = cleanLines(board.lines, 14, 240);
      if (lines.length) { out.push("Board:"); lines.forEach((l) => out.push("  " + l)); }
      return out;
    }
    if (typeof board === "string") {
      const lines = cleanLines(board, 14, 240);
      if (lines.length) { out.push("Board:"); lines.forEach((l) => out.push("  " + l)); }
    }
    return out;
  }
  function formatSummaryDue(sd) {
    if (!sd) return [];
    if (typeof sd === "string") return cleanLines(sd, 6, 240);
    if (typeof sd !== "object") return [];
    const out = [];
    if (sd.l1) out.push("L1 due: " + String(sd.l1).replace(/\s+/g, " ").trim().slice(0, 220));
    if (Array.isArray(sd.l1_source_event_ids) && sd.l1_source_event_ids.length) {
      out.push("L1 events (" + sd.l1_source_event_ids.length + "): " + sd.l1_source_event_ids.slice(0, 8).join(", "));
    }
    if (sd.l2) out.push("L2 due: " + String(sd.l2).replace(/\s+/g, " ").trim().slice(0, 220));
    if (Array.isArray(sd.l2_source_event_ids) && sd.l2_source_event_ids.length) {
      out.push("L2 events (" + sd.l2_source_event_ids.length + "): " + sd.l2_source_event_ids.slice(0, 8).join(", "));
    }
    if (!out.length && (sd.l1_package || sd.l2_package)) {
      out.push("Summary package ready (" + (sd.l1_package ? "L1" : "") + (sd.l1_package && sd.l2_package ? "+" : "") + (sd.l2_package ? "L2" : "") + ").");
    }
    return out;
  }
  function capBlock(lines, lim) {
    let s = lines.join("\n");
    if (s.length > lim) s = s.slice(0, lim).replace(/\n[^\n]*$/, "");
    return s + "\n\n";
  }

  // ---- starter pack (first message of a new chat) ----
  // profile: text block from /profile/block. board: open items. facts: [{fact, ev}]. One block, no blank lines inside
  // (stripSkvMemory cuts at the first blank line), ends with a blank line before the user's text.
  function buildStarter(profile, board, facts, opts) {
    const o = opts || {};
    const lim = o.maxChars || 3600;
    const lines = [STARTER_TAG, "Starter pack for a new chat (SKV " + PROTOCOL_VERSION + "):"];
    const constLines = formatConstitutionLines(o.constitution);
    if (constLines.length) {
      lines.push("SKV constitution rules:");
      constLines.forEach((l) => lines.push("  " + l));
    }
    const prof = cleanLines(profile, 14, 240);
    if (prof.length) { lines.push("Profile and rules:"); prof.forEach((l) => lines.push("  " + l.slice(0, 240))); }
    const projLines = [];
    if (o.activeProject) projLines.push("Active project: " + String(o.activeProject).slice(0, 120));
    if (o.projectMap) projLines.push("Map: " + String(o.projectMap).replace(/\s+/g, " ").trim().slice(0, 240));
    if (o.projectMapSkeleton) {
      const sk = typeof o.projectMapSkeleton === "string" ? o.projectMapSkeleton : JSON.stringify(o.projectMapSkeleton);
      cleanLines(sk, 6, 220).forEach((l) => projLines.push("  " + l));
    }
    cleanLines(o.projectProfile, 6, 220).forEach((l) => projLines.push("  " + l));
    if (projLines.length) {
      lines.push("Active project & map:");
      projLines.forEach((l) => lines.push("  " + l));
    }
    const boardLines = formatBoardSection(board, o.nowMs);
    boardLines.forEach((l) => lines.push(l));
    const l1l2 = cleanLines(o.l1Context, 5, 240).concat(cleanLines(o.l2Context, 5, 240));
    if (l1l2.length) {
      lines.push("Recent L1/L2 context:");
      l1l2.forEach((l) => lines.push("- " + l));
    }
    const fl = (Array.isArray(facts) ? facts : []).slice(0, 10);
    if (fl.length) { lines.push("Relevant memory:"); fl.forEach((f) => lines.push("- " + String(f.fact || "").replace(/\s+/g, " ").slice(0, 300) + (f.ev ? " [ev:" + f.ev + "]" : ""))); }
    if (lines.length === 2) return "";
    let s = lines.join("\n");
    if (s.length > lim) s = s.slice(0, lim).replace(/\n[^\n]*$/, "");
    return s + "\n\n";
  }

  // ---- 0.3.0 turn response shaping (Step 0/1, staggered 8/9/10 cadence, external pushes, turns 1-7 L1/L2) ----
  function describeTurnLayers(resp) {
    const r = resp || {};
    const stepOne = !!(r.step_one || r.layer_mode === "step_one");
    const layers = [];
    const pushes = [];
    if (r.profile_changed_by) pushes.push("profile:" + String(r.profile_changed_by).slice(0, 40));
    if (r.board_changed_by) pushes.push("board:" + String(r.board_changed_by).slice(0, 40));
    if (r.project_changed_by) pushes.push("project:" + String(r.project_changed_by).slice(0, 40));
    if (r.profile_full || (r.profile && !stepOne)) layers.push("profile");
    if (r.board && !stepOne) layers.push("board");
    if ((r.project_map_skeleton || r.project_profile) && !stepOne) layers.push("project");
    const hasSummaryDue = !!r.summary_due;
    const factCount = Array.isArray(r.facts) ? r.facts.length : 0;
    const mode = stepOne ? "step_one" : (pushes.length ? "push" : (layers.length ? "cadence" : "normal"));
    return { mode, stepOne, layers, pushes, hasSummaryDue, factCount };
  }

  function buildTurnContext(resp, opts) {
    const r = resp || {}, o = opts || {};
    const info = describeTurnLayers(r);
    if (info.stepOne) {
      return buildStarter(r.profile, r.board, r.facts, {
        maxChars: o.maxChars || 3600,
        activeProject: r.active_project || "",
        projectMap: r.project_map || "",
        projectMapSkeleton: r.project_map_skeleton || "",
        projectProfile: r.project_profile || null,
        constitution: r.constitution_full || r.constitution || null,
        l1Context: r.l1_context || null,
        l2Context: r.l2_context || null,
        nowMs: o.nowMs
      });
    }
    const lim = o.maxChars || 2400;
    const lines = [STARTER_TAG];
    if (r.profile_changed_by) {
      lines.push("Layer push (profile updated by " + String(r.profile_changed_by).slice(0, 60) + "):" + (r.profile_changed_summary ? " " + String(r.profile_changed_summary).replace(/\s+/g, " ").slice(0, 180) : ""));
    }
    if (r.board_changed_by) {
      lines.push("Layer push (board updated by " + String(r.board_changed_by).slice(0, 60) + "):" + (r.board_changed_summary ? " " + String(r.board_changed_summary).replace(/\s+/g, " ").slice(0, 180) : ""));
    }
    if (r.project_changed_by) {
      lines.push("Layer push (project updated by " + String(r.project_changed_by).slice(0, 60) + "):" + (r.project_changed_summary ? " " + String(r.project_changed_summary).replace(/\s+/g, " ").slice(0, 180) : ""));
    }
    if (r.profile_full || r.profile) {
      const prof = cleanLines(r.profile, 14, 240);
      if (prof.length) {
        lines.push(r.profile_changed_by ? "Updated profile:" : "Full profile (cadence turn 8):");
        prof.forEach((l) => lines.push("  " + l));
      }
    }
    if (r.board) {
      const bLines = formatBoardSection(r.board, o.nowMs);
      if (bLines.length) {
        lines.push(r.board_changed_by ? "Updated board:" : "Full board (cadence turn 9):");
        bLines.forEach((l) => lines.push(l));
      }
    }
    if (r.project_map_skeleton || r.project_profile || r.project_changed_by) {
      lines.push(r.project_changed_by ? "Updated project & map:" : "Active project & map (cadence turn 10):");
      if (r.active_project) lines.push("  Active project: " + String(r.active_project).slice(0, 120));
      if (r.project_map) lines.push("  Map: " + String(r.project_map).replace(/\s+/g, " ").trim().slice(0, 240));
      if (r.project_map_skeleton) {
        const sk = typeof r.project_map_skeleton === "string" ? r.project_map_skeleton : JSON.stringify(r.project_map_skeleton);
        cleanLines(sk, 6, 220).forEach((l) => lines.push("  " + l));
      }
      cleanLines(r.project_profile, 6, 220).forEach((l) => lines.push("  " + l));
    } else if (r.project_map || r.active_project) {
      const tag = r.project_map ? String(r.project_map).replace(/\s+/g, " ").trim().slice(0, 220) : String(r.active_project).slice(0, 120);
      lines.push("Project: " + tag);
    }
    const sdLines = formatSummaryDue(r.summary_due);
    if (sdLines.length && r.summary_mode !== "server") {
      lines.push("L1/L2 summary package (turns 1-7):");
      sdLines.forEach((l) => lines.push("  " + l));
    }
    const constLines = formatConstitutionLines(r.constitution_full || (r.constitution && r.constitution.stale ? r.constitution : null));
    if (constLines.length) {
      lines.push("SKV constitution:");
      constLines.forEach((l) => lines.push("  " + l));
    }
    const fl = (Array.isArray(r.facts) ? r.facts : []).slice(0, 10);
    if (fl.length) {
      fl.forEach((f) => lines.push("- " + String(f.fact || "").replace(/\s+/g, " ").slice(0, 300) + (f.ev ? " [ev:" + f.ev + "]" : "")));
    }
    if (lines.length === 1) return "";
    return capBlock(lines, lim);
  }

  // ---- vault / connections / profile ----
  const SECRET_NAME = /^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$/;
  function validSecretName(n) { return SECRET_NAME.test(String(n || "")); }
  function profileUrl(base) {
    const b = String(base || "").trim().replace(/\/+$/, "");
    return /^https:\/\/[^/\s]+/i.test(b) ? b + "/profile" : "";
  }
  // Names/metadata only: a value is never kept or returned.
  function slimSecrets(list) {
    return (Array.isArray(list) ? list : []).slice(0, 100).map((s) => ({ name: String(s.name || ""), kind: String(s.kind || "secret"), note: String(s.note || "").slice(0, 120) }));
  }
  const NAMES = { memory: "SKV Memory", chrome: "Chrome extension", import: "Chat import", lines: "Agent lines", recall: "Recall", seal: "Seal", constitution: "Constitution", vault: "Closed Vault", cubes: "Cubes", demo: "Demo" };
  function connectionList(features, secrets, drive) {
    const out = [];
    const names = (Array.isArray(secrets) ? secrets : []).map((s) => String(s.name || ""));
    const driveOn = names.some((n) => /drive|google/i.test(n)) || !!(drive && drive.ok && drive.folder);
    out.push({ id: "gdrive", name: "Google Drive", status: driveOn ? "Connected" : "Not connected", connected: driveOn });
    for (const f of Array.isArray(features) ? features : []) {
      if (!f || !f.id || f.id === "demo" || f.id === "chrome") continue;
      const on = String(f.status || "") === "On";
      out.push({ id: String(f.id), name: NAMES[f.id] || String(f.name || f.id), status: String(f.status || ""), connected: on, detail: String(f.detail || "").slice(0, 120) });
    }
    return out;
  }

  const api = {
    PROTOCOL_VERSION, STARTER_TAG,
    isShortFollowUp, contextQuery,
    isOpenTask, openItems, isOpenNote, formatTtl, openNotes, extractActiveProject, boardRequest,
    collectTurns, chunkTurns, transcriptText,
    buildStarter, describeTurnLayers, buildTurnContext,
    validSecretName, profileUrl, slimSecrets, connectionList
  };
  root.SKVStage2 = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof self !== "undefined" ? self : globalThis);
