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
  refresh();
  setupSkip();
  if (typeof module !== "undefined") module.exports = { paint, refresh };
})();
