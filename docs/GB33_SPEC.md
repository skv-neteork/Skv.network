# GB-33 — SKV search overhaul (spec v2: core + tier-1 superstructure)

Owner: Grok Bot (spec + verification). Branch `gb33`, worktree `/root/gb33-wt`, off main `1b8b50d` (tree = bce7093).
Rules: every change behind a flag, default OFF => prod behaviour unchanged with flags unset. No push / restart /
deploy without Deniz's OK. Heavy jobs only in capped side containers on the COPY of the live DB
(`/root/gb33c/skv`, snapshot 04.12 19:21 MSK), never inside `skv_api`.
History: v1 spread flags over q2s/search_v2/rest_turn (archived diff `/root/gb33/flagpatch_v1.diff`, not used).

## Architecture
```
            tier 1: turn context            tier 2: memory_search        tier 3: recall_later
 SUPER  ┌─ context_assembler.py (NEW) ─┐    (unchanged)                  (unchanged)
 (T1)   │ window · assoc · arbiter     │
        │ (frame = board/critical/layers stays in the turn chain, not duplicated)
        └──────────────┬───────────────┘
 CORE   search_v2.hybrid: stemmed FTS5 (events_fts_stem) + vectors (semantic_events) + weighted RRF
        └─ shared by all three tiers; changes here are switched by SKV_CORE_* and regression-tested on tier 2.
```

## 0. Step-0 audit (what exists vs new)
| Google advice | State in prod 1b8b50d |
|---|---|
| Russian stemmer for FTS5 | EXISTS (core): `events_fts_stem` + Snowball-style `search_v2.stem_ru` (unicode61). No change. |
| Weighted RRF k=60 | EXISTS (core): `search_v2.wrrf`, k=60, vec 1.0 / words 0.5 (rare 1.0, latin 2.0), pools 80+80, cos floor 0.35. Weights/pools differ from Google. |
| Brute-force numpy vectors | NEW: prod = hnswlib over the lazy vectorizer's WINDOW vectors (one vector per several turns). |
| Separate Q / A vectors, max-pool | NEW (T95 chunk index exists, `chunks:false`). |
| e5 prefixes | Already right in the GB-32 e5 copy (`passage:` / `query:`); e5 stays out of GB-33 (Q+A glued, 256 tokens). |
| No recency boost | PARTLY: turn applies `rerank_recency` (36 h) on deictic plans; `diversify` caps 3/day. |
| Short-message window | PARTLY: previous user lines as a separate fused list (w 0.25) + follow-up plans; the 0.65/0.25/0.10 vector blend is NEW. |

## 1. CORE changes (all tiers) — `semantic.py`, `search_v2.py`, new `evec.py`
### C1 per-event Q/A vectors — `SKV_CORE_EVEC=1`
* `app/evec.py`: matrix `/data/skv/evec/<acct>.npz` = `ids`, `M` float16 [rows x 384] mml12, `own` (row -> event).
  Per event: 1 row for the user line (`Q:`, <=600 chars) + up to 3 rows for the answer (`A:`, 450-char parts of the
  first 1350 chars). Non-Q/A events: 1 row.
* `semantic.semantic_events`: score = max over the event's rows (`np.maximum.at`), top-k by argpartition (~15k x 384,
  ~11 MB, a few ms). hnsw hits kept only for events not in the matrix (fresh turns) — `evec.merge`.
* `semantic.QVEC` context var: a caller may pass the query vector (used by the tier-1 window). Unset = embed(query).
* Build: `evec.build(acct, db_path, threads=1)`, read-only DB, atomic replace; ~26 min / 5k events / 1 CPU, 950 MB
  cap, resumable parts. Incremental append on new events = follow-up (`semantic.add_event_now` hook).
### C2 weighted RRF — `SKV_CORE_RRF2=1`
* `search_v2.hybrid`: pools 40 + 40, `wrrf(sem[:40], words[:40], 1.0, ww)`, `ww = SKV_CORE_RRF2_WW` (1.2);
  latin/digit term boost kept (`max(ww, 2.0)`) unless `SKV_CORE_RRF2_LATIN=0`. Cos floor + name filter unchanged.
### Core regression (required)
Same gold through tier 2 the way an agent calls it: `search_pack.retrieve_wide -> diversify` (= memory_search order)
-> Recall@40 / Hit@5 / MRR@5 on the live copy (`gb33_eval2.py`, lists `prodwide` / `prod`); T95 Hit@5 (memory_search
path) >= 0.444; T90 (aic) >= 0.976. recall_later uses the same `hybrid`, covered by T90.

## 2. SUPERSTRUCTURE (tier 1 only) — new `context_assembler.py`, switch `SKV_ASSEMBLER=new|old`
Interface:
* `assemble(account, user_message, search_as="", recent_turns=None, budget_chars=1500) -> [fact]`
  fact = `{ev, event_id, date, text, score, why}`.
* `turn_hits(account, user_message, search_as, recent_turns, keep=8)` -> rows in the `rest_turn._hits` shape, so the
  existing chain (merge_status_newest, layers/frame, rank, compact_facts, select_facts) is unchanged.
* `sa_nudge(user_message, search_as) -> str`.
Hooks (the only edits outside the module): `rest_turn._turn_hits` — `if mode()=="new": hits = turn_hits(...)` instead
of `_hits(/search)`, and no `rerank_recency`; `turn_pack` — prepend `sa_nudge` to `next_step`, `search_as_needed: true`.
Skip/slice/directive plans (turn diet) stay before the hook.
Stages (each its own flag, env wins):
1. query — message + agent `search_as` forms (`q2s.sanitize`, max 3). Message weight 1.0, or 0.3 when search_as is
   given (`SKV_CA_W_MSG_WITH_SA`). Short/pointer message (< 4 significant terms or там/это/его/помнишь/что с/ну что/
   а почему) without search_as and with recent user lines -> window vector normalize(0.65 msg + 0.25 prev1 + 0.10
   prev2) via `semantic.QVEC`, words of msg + prev1 (`SKV_CA_WINDOW`, default on).
2. retrieve — CORE `search_v2.hybrid` once per query string (pool 40).
3. fuse — RRF k=60 over those lists; no recency term. Optional: association list (C-A below), L1 boost (C-C).
4. shape — `search_text._out`, `search_pack.diversify` (quote derank, 2/episode, 3/day), `search_pack.package`.
5. arbiter (optional, C-B below).
6. search_as nudge — when the agent sent no search_as on a short/pointer message: next_step = "Short message without
   search_as: call turn again with search_as = your reading of it from the previous turns (6-15 words, topic +
   names)." The window is the fallback for agents that skip it.

### Superstructure experiments (flags, measured alone and together on the live copy)
* A. Association expansion `SKV_CA_ASSOC=1`: separate sqlite `/data/skv/assoc/<acct>.sqlite` (`nb(a,b,w)`), built
  offline by `context_assembler.build_assoc`. Terms: `search_v2` stems + latin terms (pymorphy3 is NOT in the image;
  adding it = a dependency change, later). Unit = event + adjacent turn of the same session; weight PPMI x idf;
  hub terms (df > 15 %) excluded; min count 3; top 20 per term. Query: top 5 neighbours -> one FTS list, weight 0.3.
* B. Arbiter `SKV_CA_ARBITER=1`: final 5 = <= 2 from the last 50 turns, >= 3 older, OFF for status/pointer messages
  (ну что/что там/сегодня/статус/вчера/итог or short/pointer); near-duplicate drop by cosine of per-event Q vectors,
  threshold `SKV_CA_DUP` calibrated from the measured pair distribution (mml12: random-pair 99.5th pct; e5 range
  0.70-1.00 needs its own, 0.85 is too low); older original kept. `critical` rows shown untrimmed (frame, turn_pack).
* C. L1 intersection boost `SKV_CA_L1BOOST=1`: x1.5 for an event whose L1 (summary_l1 rowid range) is in the L1
  vector top 5.
* Board slots in every turn: spec only (frame already gives board/critical; measure char budget first).

## 3. Step 4 reranker — `SKV_RERANK=1`, SPEC ONLY
`Horizon-Labs/multilingual-reranker-small` ONNX INT8 (~150-200 MB) on top-25 after fusion, 256 tokens,
`intra_op_num_threads=2`, lazy load. Before: MemAvailable must stay > 800 MB with skv_api + model (today 1.0-1.8 GB
free of 3.8 GB); p95 < 300 ms; licence check; weights local, no external API. Placement: superstructure first
(tier 1), core later if it pays.

## Test stand and gates (live copy, no date cutoff)
`/root/skv-tasks/gb33_eval2.py`: 24 direct + 7 context + 8 gold8 + 8 short cases (Gemini-drafted, gold verified,
`gb33_ctx_extra.json`); lists fts / vec / chunks / evec / hyb / prodwide / prod / asm; short cases reported with and
without agent search_as. Gates: 8-gold >= 7/8 BOTH modes; T90 aic >= 0.976 (span 34/41); T95 Hit@5 >= 0.444;
61-turn replay 0 empty; no Hit@5 regression on the direct cases vs prod.

## Deploy (only after Deniz's OK)
Backup tag + bundle; ff-merge gb33 (code inert with flags off); build `/data/skv/evec/<acct>.npz` ALONE in a capped
container before enabling `SKV_CORE_EVEC`; flags via `.env` need a container recreate (safe_restart = docker restart
does not reload env) — or move them to `/data/skv/search_config.json`; health; live 8-gold both modes.
Rollback = unset flags + restart (or revert the merge).

## Results 04.12 (live-DB copy 19:21 MSK, no cutoff; R40/H5/MRR5; asm = assembler final list, R40 there = top 20)
| variant | direct 24: memory_search (prod order) | direct 24: tier-1 asm | 8-gold asm | short 14 no-sa asm | short 14 with sa asm | turn hits direct / g8 / short no-sa / short sa |
|---|---|---|---|---|---|---|
| prod 1b8b50d | 19/13/0.45 | – | – (prod 8/7/0.79) | – (prod 6/4/0.23) | – (prod 13/11/0.66) | 9/24, 6/8, 1/14, 8/14 |
| C1 evec | 18/14/0.51 | – | – | – | – | 11/24, 6/8, 2/14, 9/14 |
| C2 rrf2 | 18/14/0.46 | – | – | – | – | 10/24, 6/8, 1/14, 8/14 |
| C3 fts Q/A | 19/13/0.45 | – | – | – | – | 10/24, 6/8, 1/14, 8/14 |
| C1+2+3 | 17/15/0.49 | – | – | – | – | 11/24, 7/8, 1/14, 9/14 |
| C1+2+3 + asm (window replaces msg) | 17/15/0.49 | 15/15/0.53 | 8/8/0.71 | 2/2/0.11 | 10/10/0.51 | 12/24, 8/8, 2/14, 7/14 — gate g8 6/8 FAIL |
| + arbiter / + L1 / + assoc / all | same core | 15 / 16 / 13 / 13 H5 | 8 / 8 / 7 / 6 | 2 / 2 / 3 / 3 | 10 / 10 / 10 / 9 | arbiter = no change; L1, assoc, all = worse MRR |
| **C1 + asm v3 (ae2)** | 18/14/0.51 | **17/17/0.55** | 7/7/0.67 | **8/8/0.38** | 11/11/0.58 | **13/24, 7/8, 2/14, 9/14** |
Gates ae2: 8-gold 7/8 nosa + 7/8 sa (top5 8/8), T90 aic 0.976, span 34/41, T95 Hit@5 0.556 (prod 0.444), replay 61 / 0 empty — PASS.
Dedup calibration (mml12 Q rows): random pairs p99.9 = 0.88, explicit retellings median 0.90 -> SKV_CA_DUP 0.90.
Window v3: pointer word -> window replaces the message; short without pointer -> message kept + window list 0.6
(window-replaces-all failed gold8: real recent lines pushed "первый пользователь"/"Т-пары" out).
Recommended prod config: SKV_CORE_EVEC=1, SKV_ASSEMBLER=new (C2/C3/assoc/L1/arbiter stay off).
