// Toolbar popup: on/off switch, per-chat skip, and status. Never reads or shows the key itself.
(function () {
  const $ = (id) => document.getElementById(id);
  function paint(on, hasKey) {
    $("enabled").checked = on;
    $("state").textContent = on ? "ON: turns are saved" : "OFF: nothing is sent";
    $("state").className = on ? "on" : "off";
    $("key").textContent = hasKey ? "set" : "not set (open Settings)";
  }
  function refresh() {
    chrome.runtime.sendMessage({ type: "diag" }, (d) => {
      void chrome.runtime.lastError;
      d = d || {};
      paint(d.enabled !== false, !!d.hasKey);
      if ($("ver") && d.version) $("ver").textContent = d.version;
      $("diag").textContent = "last ok: " + (d.lastOk || "-") + "\nlast err: " + (d.lastErr || "-");
    });
  }
  $("enabled").addEventListener("change", async () => {
    const on = $("enabled").checked;
    await chrome.storage.local.set({ enabled: on });
    refresh();
  });
  function setupSkip() {
    const row = $("skipRow");
    const box = $("skipChat");
    if (!row || !box || !chrome.tabs || !chrome.tabs.query) return;
    chrome.tabs.query({ active: true, currentWindow: true }, (tabs) => {
      const tab = tabs && tabs[0];
      if (!tab || tab.id == null) return;
      chrome.tabs.sendMessage(tab.id, { type: "chatSkipQuery" }, (r) => {
        void chrome.runtime.lastError;
        if (!r || !r.key) return;
        row.hidden = false;
        box.checked = !!r.skipped;
        box.onchange = () => {
          chrome.tabs.sendMessage(tab.id, { type: "chatSkipSet", on: box.checked });
        };
      });
    });
  }
  $("opts").addEventListener("click", (e) => { e.preventDefault(); chrome.runtime.openOptionsPage(); });

  // ---- 0.2.0 Stage 2A: profile, import, board, vault, connections (all in the extension popup, never in the chat page) ----
  const S2 = () => (typeof self !== "undefined" && self.SKVStage2) || {};
  const ask = (msg) => new Promise((res) => { try { chrome.runtime.sendMessage(msg, (r) => { const le = chrome.runtime.lastError; res(r || { error: "no_reply", message: le ? le.message : null }); }); } catch (e) { res({ error: "ext_context", message: String(e.message || e) }); } });
  const say = (id, t) => { const el = $(id); if (el) el.textContent = t; };
  const err = (r) => "Error: " + (r.message || r.error);
  function el(tag, text, cls) { const e = document.createElement(tag); e.textContent = text; if (cls) e.className = cls; return e; }

  async function openProfile() {
    const st = await ask({ type: "status" });
    const url = (S2().profileUrl || (() => ""))(st.base);
    if (!url) return say("importMsg", "Server address is not set. Open Settings.");
    chrome.tabs.create({ url });
  }
  async function importChat() {
    say("importMsg", "Reading this chat…");
    const tab = await new Promise((res) => chrome.tabs.query({ active: true, currentWindow: true }, (t) => res(t && t[0])));
    if (!tab || tab.id == null) return say("importMsg", "Open a supported chat tab first.");
    const col = await new Promise((res) => chrome.tabs.sendMessage(tab.id, { type: "chatCollect" }, (r) => { void chrome.runtime.lastError; res(r); }));
    if (!col || !col.turns) return say("importMsg", "No chat found on this tab (ChatGPT or Gemini). Reload the tab and retry.");
    const turns = S2().collectTurns(col.turns, null), batches = S2().chunkTurns(turns, 20);
    if (!turns.length) return say("importMsg", "No visible messages to import.");
    let imported = 0, sent = 0;
    for (let i = 0; i < batches.length; i++) {
      say("importMsg", "Importing… batch " + (i + 1) + " of " + batches.length + " (" + sent + "/" + turns.length + " messages)");
      const r = await ask({ type: "import_chat", turns: batches[i], site: col.site });
      if (r.error) return say("importMsg", err(r) + "\nImported so far: " + imported + " pairs from " + sent + " messages.");
      imported += r.imported || 0; sent += r.sent || 0;
    }
    say("importMsg", "Done: " + sent + " messages sent, " + imported + " turns saved to SKV.");
  }
  async function loadBoard() {
    say("boardMsg", "");
    const r = await ask({ type: "board_list" }), box = $("boardList"), notesBox = $("boardNotes"), projBox = $("projectInfo");
    if (r.error) { box.textContent = err(r); if (notesBox) notesBox.textContent = ""; if (projBox) projBox.textContent = ""; return; }
    if (projBox) {
      const proj = r.project || (S2().extractActiveProject ? S2().extractActiveProject(r.items) : null);
      if (proj && (proj.name || proj.mapTitle)) {
        projBox.textContent = "Project: " + (proj.name || proj.id) + (proj.mapTitle ? " · Map: " + proj.mapTitle : "");
      } else {
        projBox.textContent = "";
      }
    }
    box.textContent = "";
    const open = S2().openItems ? S2().openItems(r.items, 30) : (Array.isArray(r.items) ? r.items.filter((i) => i && String(i.kind || "").toLowerCase() === "task" && ["todo", "doing", "blocked"].includes(String(i.status || "").toLowerCase())) : []);
    if (!open.length) { box.textContent = "No open tasks."; }
    else {
      open.forEach((it) => {
        const row = el("div", "", "it"), lab = el("span", "[" + it.status + "] " + it.title); lab.title = it.id;
        const mk = (txt, fn) => { const b = el("button", txt); b.onclick = fn; return b; };
        const act = (a, extra, onOk) => async () => {
          const x = await ask({ type: "board_act", act: Object.assign({ action: a, id: it.id }, extra || {}) });
          say("boardMsg", x.error ? err(x) : "Updated.");
          if (!x.error && onOk) onOk();
          loadBoard();
        };
        row.appendChild(lab);
        const bt = el("span", "");
        if (it.status === "todo") bt.appendChild(mk("Start", act("start")));
        bt.appendChild(mk("Update", () => {
          const title = $("bTitle").value.trim();
          if (!title) { $("bTitle").value = it.title; $("bTitle").focus(); return say("boardMsg", "Edit the title above, then click Update again."); }
          return act("update", { title }, () => { $("bTitle").value = ""; })();
        }));
        bt.appendChild(mk("Done", () => {
          const res = $("bResult").value.trim();
          if (!res) return say("boardMsg", "Type the result in the Result box, then click Done.");
          return act("done", { result: res }, () => { $("bResult").value = ""; })();
        }));
        row.appendChild(bt); box.appendChild(row);
      });
    }
    if (notesBox) {
      const notes = Array.isArray(r.notes) ? r.notes : (S2().openNotes ? S2().openNotes(r.items, 20) : []);
      notesBox.textContent = "";
      if (notes.length) {
        notesBox.appendChild(el("div", "Open notes:", "msg"));
        notes.forEach((n) => {
          const row = el("div", "", "it");
          const lab = el("span", n.title); lab.title = n.id;
          row.appendChild(lab);
          if (n.ttl) row.appendChild(el("span", "ttl:" + n.ttl, "tag"));
          notesBox.appendChild(row);
        });
      }
    }
  }
  async function addTask() {
    const title = $("bTitle").value.trim();
    const r = await ask({ type: "board_act", act: { action: "add", title } });
    say("boardMsg", r.error ? (r.error === "title_required" ? "Type a task title first." : err(r)) : "Task added.");
    if (!r.error) { $("bTitle").value = ""; loadBoard(); }
  }
  async function loadVault() {
    const r = await ask({ type: "vault_list" }), box = $("vaultList");
    if (r.error) { box.textContent = err(r); return; }
    box.textContent = r.secrets.length ? r.secrets.map((s) => s.name + (s.note ? " — " + s.note : "")).join("\n") : "No secrets yet.";
  }
  async function saveSecret() {
    const name = $("vName").value.trim(), value = $("vValue").value;
    const r = await ask({ type: "vault_put", name, value });
    $("vValue").value = "";                      // clear at once, success or not
    if (r.error) return say("vaultMsg", err(r));
    $("vName").value = ""; say("vaultMsg", "Saved " + r.name + " to Vault. Use [vault:" + r.name + "] in chats."); loadVault();
  }
  async function loadConnections() {
    const r = await ask({ type: "connections" }), box = $("connList");
    if (r.error) { box.textContent = err(r); return; }
    box.textContent = "";
    r.services.forEach((s) => { const row = el("div", "", "it"); row.appendChild(el("span", s.name)); row.appendChild(el("span", s.status + (s.detail ? " · " + s.detail : ""), s.connected ? "ok" : "no")); box.appendChild(row); });
  }
  const on = (id, ev, fn) => { const e = $(id); if (e) e.addEventListener(ev, fn); };
  on("profile", "click", openProfile); on("connManage", "click", openProfile);
  on("importChat", "click", importChat);
  on("bAdd", "click", addTask); on("bRefresh", "click", loadBoard);
  on("vSave", "click", saveSecret);
  on("boardBox", "toggle", () => { if ($("boardBox").open) loadBoard(); });
  on("vaultBox", "toggle", () => { if ($("vaultBox").open) loadVault(); });
  on("connBox", "toggle", () => { if ($("connBox").open) loadConnections(); });
  refresh();
  setupSkip();
  if (typeof module !== "undefined") module.exports = { paint, refresh, importChat, saveSecret };
})();
