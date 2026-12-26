# SKV Network — Implementation Report (Step 0 + T178, T179, T180, T177)

> **Branch:** `main` (local commits only; not pushed, no services restarted)  
> **Public MCP Tools:** **16** (exact parity between `src/app/mcp_public_tools.py` and `mcp/mcp_skv.py`; `tools/list` = 15,099 bytes, `ops/check_mcp_public_sync.py` ok)  
> **Code Map (Graphify):** Used `/root/tools/graphify/out/graphify-out/graph.json` before every phase; immediately located `ops/evolver.py` (`send_digest`, `feedback_since`), `vault_inject.py`, `archive_store.py`, `drive_files.py`, and `search_text.py` without broad repo greps.

---

## Commits (in execution order)

| Step / Phase | Commit | Summary |
|---|---|---|
| **Step 0 (CI Fix)** | `1b0d210` | Updated `tests/test_t75_tools_list_size.py` and `tests/test_t76.py` from legacy 39 tools to the 16 consolidated public MCP tools. |
| **Plan Finalization** | `d5f7ca2` | Updated `docs/plan_t177_t180.md` to reflect Deniz's 4 finalized decisions. |
| **Phase 1 (T178)** | `2774943` | Visible SKV feedback: `SHORT`/`SUGGEST`, 1-line `step_zero_light`, reactive friction-only `feedback_hint` (0 tokens on healthy turns, 10-turn cooldown), real actor attribution + secret scrubbing (`src/app/feedback_store.py`), owner-only `PATCH /api/v7/feedback/{id}`, no board spam, enhanced 24h feedback block in `ops/evolver.py` daily digest. |
| **Phase 2 (T179)** | `6b685ce` | Chat-first service connections (`src/app/connections.py`): Mode A one-time `/v/setup/<token>` form enabled by default; Mode B chat-direct secret disabled by default and gated by owner-only Profile opt-in + `user_confirmed=true` + single-host pinning (no domain widening on existing secrets); `vault_inject` connection mode, `Basic` auth base64 + scrubbing, `headers` pass-through, chain isolation. |
| **Phase 3 (T180)** | `b6f00b7` | Full memory export & Drive backup (`src/app/memory_export.py`): 1 account-wide secret-scrubbed ZIP with per-memory-line folders (`lines/<line>/json/` + `markdown/` including >90d cold archive, verified zero leaks via `memory_pack888.leak_names()`), `SKV/Backups/` upload with default `retention_count=12` pruning, REST endpoints, Profile UI buttons, daily backup loop, `drive(action="backup|export")`. |
| **Phase 4 (T177)** | `a08a8ee` | Zero-LLM, zero-ffmpeg Google Drive indexing (`src/app/drive_indexer.py`): local text/code line-range (`L1-L40`) & PDF page (`p.N`) chunking into `drive_chunks` + FTS5; chat-agent `description`/`summary`/`tags` indexing for image/audio/video; per-user OAuth access-token auto-refresh; ultra-compact `_drive_hits()` in `turn()` (`<=3` hits, `<=220` chars, chain-isolated); `drive(action="search|status")`. |

---

## Files Created & Modified

- **New:**
  - `src/app/feedback_store.py`
  - `src/app/connections.py`
  - `src/app/memory_export.py`
  - `src/app/drive_indexer.py`
  - `tests/test_t178_feedback_visibility.py`
  - `tests/test_t179_connections.py`
  - `tests/test_t180_memory_export.py`
  - `tests/test_t177_drive_indexing.py`
  - `docs/plan_t177_t180.md`, `docs/report_t177_t180.md`
- **Modified:**
  - `src/app/mcp_public_tools.py`, `src/app/feature_offer.py`, `src/app/step_zero_light.py`, `src/app/rest_turn.py`
  - `src/app/routers/v7/models.py`, `src/app/routers/v7_cubes.py`, `src/app/routers/vault_router.py`, `src/app/routers/v7_memory.py`, `src/app/routers/drive_http.py`
  - `src/app/vault_inject.py`, `src/app/drive_files.py`, `src/app/search_text.py`, `src/app/startup.py`, `src/app/profile.html`
  - `mcp/mcp_skv.py`, `mcp/tools_drive.py`, `ops/evolver.py`
  - `tests/test_t75_tools_list_size.py`, `tests/test_t76.py`

---

## Targeted Test Results (`/root/skv-core/runtime/mcp_venv/bin/pytest -q`)

| Suite | Result |
|---|---|
| Step 0: `test_t75_tools_list_size.py`, `test_t76.py`, `test_mcp_public_sync.py` | **26 passed, 1 skipped** |
| Phase 1 (T178): `test_t178_feedback_visibility.py` + MCP sync | **15 passed** |
| Phase 2 (T179): `test_t179_connections.py`, `test_access_registry.py` + MCP sync | **23 passed** |
| Phase 3 (T180): `test_t180_memory_export.py`, `test_memory_pack888.py`, `test_offsite_drive.py` + MCP sync | **35 passed** |
| Phase 4 (T177) + Combined: `test_t177_drive_indexing.py`, `test_drive_oauth_state.py`, `test_t178_feedback_visibility.py`, `test_t179_connections.py`, `test_t180_memory_export.py`, `test_t75_tools_list_size.py`, `test_t76.py`, `test_mcp_public_sync.py` | **48 passed, 1 skipped** |
| `ops/check_mcp_public_sync.py` | **`mcp_public_tools sync ok`** |
