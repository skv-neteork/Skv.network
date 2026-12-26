# Spec: Lightweight Auto-Capture Hints in `turn` (`capture_hints`)

- **Status:** Draft architectural spec (2026-12-26)
- **Owner request:** Deniz — agents sometimes register new accounts, publish to directories/channels, or agree on lasting decisions and forget to save them into `CONN_<PROJECT>`, `critical`, board, or Vault.
- **Core principle:** **«Шёпот, а не надзиратель»** — zero nagging, zero LLM on the server, max 1 optional one-line hint per turn, 0 extra tokens on ~90–95% of turns.

---

## 1. Коротко для владельца (Plain-Language Summary)

**Вопрос Дениза:** должен ли сервер SKV сам замечать в ходе работы новые важные сущности (новые аккаунты/сервисы, опубликованные ссылки/каналы, пароли/ключи, итоговые решения) и мягко напоминать агенту записать их в `CONN_SKV` / `critical` / `vault` / доску?

**Ответ:** **Да, но строго как тихая необязательная подсказка, а не как «обязанность со штрафом».**

Как это будет работать в жизни:
1. Сервер **без нейросети** (за <2 мс, простыми правилами) просматривает уже очищенный от секретов текст хода.
2. Если видит конкретный факт (например: агент написал *«подал SKV в каталог AlternativeTo»*, а `AlternativeTo` ещё нет в `CONN_SKV`), сервер добавляет **одну короткую строку** в `guidance.optional` (~25–35 токенов).
3. Если агент уже записал это в текущем ходе, или сервис уже есть на доске, или об этом уже подсказывали — **сервер молчит (0 токенов)**.
4. Подсказка **никогда не блокирует ответ**, **не портит печать** (`seal`), **не эскалирует в `Overdue duty`** и **не переписывает `CONN_SKV` / `critical` сама** (чтобы не натащить мусор и не сломать формат).
5. Если агент игнорирует подсказки 3 раза подряд, сервер сам «приглушает звук» (увеличивает паузу), чтобы агенту всегда было комфортно.

---

## 2. Why Existing Mechanisms Are Not Enough (and Must Stay Separate)

`/root/skv-core` already has three related mechanisms. Each has a different job and should **not** be overloaded:

| Existing module | What it does today | Why it does NOT solve this problem |
|---|---|---|
| [`src/app/critical_auto.py`](../src/app/critical_auto.py) | Regex fallback inside `account_memory.queue_turn()` that silently saves raw URLs/emails/phones/names when `>>>` is absent. | Captures bare strings without meaning (cannot know *why* a URL matters), never updates `CONN_<PROJECT>`, and silent auto-writes risk filling the 400-token `critical` budget (`memory_v2.py:23`). |
| [`src/app/duty_rules.py`](../src/app/duty_rules.py) | Escalating mandatory compliance (`l1`, `l2`, `critical`, `sensitive`, `profile`, `cube`, `vote`). Pins `Overdue duty ...` after 4 ignores and adds seal violation badges via `turn_pack/steps.py:detect_seal_violations()`. | Escalating heuristic guesses would cause false-positive nagging and seal penalties — directly violating Rule #1 (*«перегружать агента нельзя»*). |
| [`src/app/vault.py`](../src/app/vault.py) (`scrub()`) | Auto-encrypts raw secrets in `/remember` into `[vault:auto_<kind>_<fp>]` (`routers/v7/memory_remember.py:95-101`). | Protects leaked secrets silently, but does not remind the agent to name the secret cleanly, register a Mode A connection (`vault_inject`), or record the service in `CONN_<PROJECT>`. |

**Design decision:** Keep `capture_hints` strictly inside `guidance.optional` (`turn_pack/steps.py:classify_guidance()`), completely decoupled from `duty_rules` and `guidance.mandatory`.

---

## 3. Signal Taxonomy (Zero-LLM, High-Precision)

A turn emits **at most 1 hint**, chosen by priority order (`vault` > `conn` > `publish` > `decision`). Every detector runs on **already-scrubbed, code/quote-stripped** text and requires **positive structural evidence** (never loose single keywords).

| Priority | Kind | Target | Reliable Zero-LLM Detection Rule | Negative Guards (Skip If) | Actionable 1-Line Hint (`guidance.optional`, ≤140 chars) |
|---|---|---|---|---|---|
| **1** | `vault` | Vault / `vault_inject` | **1A:** `/remember` returned non-empty `vaulted` (`auto_*` secret was just scrubbed on this turn).<br>**1B:** Completed action verb (`создал/сгенерировал/получил/выпустил/created/generated/issued/rotated`) + credential noun (`пароль/токен/api.?key/secret/credentials/app.?password/ssh.?key`) within ±60 chars. | `sensitive` already passed on this turn; `[vault:...]` already present (for 1B); placeholder values (`xxx`, `your_key`, `<token>`). | **1A:** `capture: secret auto-vaulted as [vault:<name>]; rename in Vault or register API via vault_inject (never paste in chat/CONN).`<br>**1B:** `capture: new credential mentioned; keep secret in Vault ([vault:name] or vault_inject Mode A), never in CONN or critical.` |
| **2** | `conn` | `CONN_<PROJECT>` (board) | Completed registration/setup verb (RU: `зарегистрировал\w*`, `создал\w*\s+(?:аккаунт\|канал\|профиль\|бот\|страницу\|учётк\w*)`, `подключил\w*`, `завёл\w*`; EN: `registered`, `created (?:an? )?(?:account\|channel\|profile\|bot\|page)`, `signed up (?:on\|for\|at)`, `connected to`) **+** identifiable service name (known platform host from URL, or capitalized service name within ±60 chars). | Sentence is a question (`?`), future/modal/plan (`нужно`, `давай`, `надо`, `plan to`, `should`, `let's`, `TODO`); `note` starts with `conn:`; service already in `CONN_*`, `service_connections`, or `access_registry`. | `capture: new service "<Service>"? Update CONN_<PROJ> via turn(note="conn: ..., <Service> (SKV)") — names/owners only, no URLs/emails/secrets.` |
| **3** | `publish` | `critical` or board registry note | Completed publication/submission verb (RU: `опубликовал\w*`, `выложил\w*`, `подал\w*\s+(?:заявку\|в каталог\|на)`, `отправил\w* на модерацию`, `разместил\w*`, `задеплоил\w*`; EN: `published`, `submitted (?:to\|on)`, `listed on`, `launched on`, `deployed to`) **+** non-junk public `https://` URL. | `critical` already sent on this turn; substantive board `note` (`add`/`update`/`done`) already sent; URL is junk (`critical_auto.is_junk("link", url)` or `localhost`, `skv.network/s/`, `skv.network/v/setup/`, docs/CDN/image URL, URL with query auth tokens); normalized `host+path` already in explicit `CRITICAL:`/`>>>` or open `board_items`. | `capture: published on <host>? Save lasting fact via turn(critical="<Service>: published/submitted, <status>") or board note (no URLs in CONN).` |
| **4** | `decision` | `critical` or `profile` | **Strict** finalized decision marker (RU: `(?:окончательно )?(?:решили\|утвердили\|договорились\|приняли решение\|отныне)\s*(?::\|что\|—\|-)`; EN: `(?:finally )?(?:decided\|agreed\|approved\|locked in\|standing rule)\s*(?::\|that\|to\b\|—\|-)`) followed by ≥25 non-filler chars. | Ends with `?`; uncertainty/draft words (`не решили`, `пока не`, `может`, `вариант`, `предлагаю`, `maybe`, `draft`, `option`, `if we`); `critical`, `profile`, or real `note` already sent; `duty_rules` already fired `critical`/`profile` on this turn; similar text (Jaccard ≥0.55) already in recent `CRITICAL:` or active `profile_rows`. | `capture: lasting decision? Save via turn(critical="...") or standing rule via turn(profile=...) — skip if temporary.` |

### Step 1 vs Step 2 Scanning (Two-Step `turn` Ergonomics)

SKV `turn` runs in two steps per user message (`turn(user_message)` → `turn(user_message, draft)`):
- **Step 1 (context turn, `answer/draft` empty):** Scan `user_message` only. If the *user* announced a newly created account, published link, or lasting decision, the agent sees the optional hint **before** Step 2 and can include `note="conn: ..."` or `critical="..."` directly in Step 2 with **zero extra tool calls**.
- **Step 2 (save turn, `answer/draft` present):** Scan `answer/draft` only (plus `vaulted_names` from `/remember`). This catches durable work the *agent* just completed (browser registration, directory submission, deployment) without re-triggering on Step 1's `user_message`.
- Because both steps share the per-session fingerprint cache in `tp_sess`, the same signal can **never** fire on both Step 1 and Step 2.

---

## 4. Anti-Noise & Agent Fatigue Controls

| Control | Concrete Rule | Where Enforced |
|---|---|---|
| **Max 1 hint / turn** | Priority shortlist stops at first match; ≤140 chars (~25–35 tokens). Quiet turns add **0 bytes**. | `capture_hints.suggest()` |
| **Optional only** | Appended only to `resp["guidance"]["optional"]`. Never in `guidance.mandatory`, `next_step`, `duties`, or `seal`. | `turn_pack/steps.py:classify_guidance()` |
| **Same-turn suppression** | If the agent already sent `note="conn: ..."`, `critical="..."`, `profile=...`, `sensitive=...`, or a substantive `note`, suppress the matching signal class(es) automatically. | `capture_hints.suggest()` |
| **Existing-state dedup** | Check `CONN_*` (`board_items`), `service_connections` (`connections.list_connections`), `access_registry`, recent explicit `CRITICAL:`/`>>>` rows in `event_metadata` (**excluding `own_event_id`!**), active `profile_rows`, and open `board_items` — all scoped strictly to `chain_id`. | `capture_hints._is_already_recorded()` |
| **Per-entity TTL (25 turns)** | Fingerprint `sha1(f"{kind}:{norm_entity}")[:10]` saved in `tp_sess.seen_json["cap_seen"]` (ring buffer, max 40 entries). Same entity/URL/decision is silenced for **25 turns**. | `turn_pack/core.py` (`_load_sess` / `_seen_blob`) |
| **Global cooldown (3 turns)** | `cap_last_turn` in `tp_sess`: after any capture hint, stay silent for the next **3 turns** (only `vault` 1A auto-vaulted raw secret may bypass once per unique vault ref). | `capture_hints.suggest()` |
| **Fatigue auto-backoff** | `cap_streak` increments if the agent makes no capture write (`critical`/`note`/`profile`/`sensitive`) after a hint; resets to 0 on any capture write. At `cap_streak >= 3`, global cooldown doubles to **8 turns** and `decision` hints pause for the session. | `capture_hints.suggest()` |
| **Busy / noisy turn skip** | Skip entirely when: `verdict == "revise"`, `is_step_one` (`first`/`compressed`/`context_reset`), `len(guidance.mandatory) >= 2`, `chat` mode (`topics.current_card()["mode"] == "chat"`), or non-interactive source (`guard2_ext*`, `ext*`, `hook*`, `import*`, `server_fallback`). | `capture_hints.suggest()` |
| **Instant kill-switch** | `/data/skv/memory_config.json`: `"capture_hints": false` (hot-reloaded on mtime via `memory_v2.config()`, no restart) or env `SKV_CAPTURE_HINTS=0`. | `capture_hints.enabled()` |

> **Important ordering subtlety caught in code review:** On Step 2, `POST /remember` runs `account_memory.queue_turn()` (which calls `critical_auto.capture()`) **before** `turn_pack.finish()` runs. Therefore, dedup for `publish`/`decision` MUST query explicit `CRITICAL:`/`>>>` records in `event_metadata` **with `event_id != own_event_id`**, and MUST NOT treat `critical_auto` rows as proof that the agent already recorded a curated critical fact.

---

## 5. Exact Data Flow & Minimal Touchpoints in `/root/skv-core`

Both REST (`src/app/rest_turn.py`) and MCP (`mcp/tools_turn.py` + `mcp/mcp_skv.py`) already funnel through a single shared stage: `app.turn_pack.finish(resp, ctx)`. Putting the hook there guarantees identical behavior across REST and MCP with minimal code.

```mermaid
flowchart LR
    A["REST rest_turn.py:_pack_turn()<br/>or MCP mcp_skv.py:_t84_pack()"] --> B["turn_pack/core.py:finish(resp, ctx)"]
    B --> C["Load tp_sess state<br/>(cap_seen, cap_last_turn, cap_streak)"]
    C --> D["capture_hints.suggest(...)<br/>scrub -> strip code/quotes -> detect -> dedup -> cooldown"]
    D --> E["turn_pack/steps.py:classify_guidance()<br/>append to guidance.optional (max 1 line)"]
    E --> F["Save tp_sess state"]
    F --> G["board.paint_turn() -> topics.strip_work_load() -> turn_layer.shape_second_turn()"]
```

Note why `guidance.optional` survives the entire post-processing chain unchanged:
- `turn_layer.py:28` includes `"guidance"` in `PROTECTED` (never trimmed by token budgets).
- `turn_layer.py:326-349` does **not** include `"guidance"` in `SECOND_TURN_STRIP_KEYS` (preserved on lightweight 2nd turns).
- `topics.py:strip_work_load()` runs after `paint_turn`, and `capture_hints` already skips `chat` mode directly via `topics.current_card()`.

### Exact File Touchpoints

| File | Function / Lines | Change (~LOC) |
|---|---|---|
| **`src/app/capture_hints.py`** *(new)* | `enabled()`, `suggest()`, `_sanitize_input()`, `_detect_vault/conn/publish/decision()`, `_is_already_recorded()`, `_safe_hint_line()` | **~130 LOC** (MVP). Fail-soft (`try/except`, never raises), read-only DB access (`mode=ro`), zero new DB files or tables. |
| **`src/app/turn_pack/core.py`** | `_load_sess()` (~L890), `_seen_blob()` (~L950), `finish()` (~L2093–L2158) | **~15 LOC**: persist `cap_seen`, `cap_last_turn`, `cap_streak` in existing `tp_sess.seen_json`; call `capture_hints.suggest()` right before `_save_sess()` and `classify_guidance()`. |
| **`src/app/turn_pack/steps.py`** | `classify_guidance()` (L454–L523) | **~4 LOC**: accept optional `capture_hint=""`; append `_clean_step_line(capture_hint, sensitive=sensitive)` to `optional`. |
| **`src/app/rest_turn.py`** | `_turn_inner()` (~L1542), `_pack_turn()` (L656–L703) | **~6 LOC**: forward `_vaulted` (popped before response) + `critical`, `profile_sent`, `sensitive_sent`, `source` into `_ctx` for `_tp.finish()`. |
| **`mcp/tools_turn.py` & `mcp/mcp_skv.py`** | `_turn_core_render()` (`tools_turn.py:868`), `_t84_pack()` (`mcp_skv.py:2263–2311`) | **~6 LOC**: forward the same 5 fields (`_vaulted`, `critical`, `profile_sent`, `sensitive_sent`, `source="mcp"`) into `_ctx`. |

Total wiring outside the new module: **~31 LOC**, zero schema migrations, zero new background threads, zero LLM calls.

---

## 6. Security & Edge Cases

1. **Zero Secret / Email Leakage Into Hints (Defense in Depth):**
   - **Input gate:** Run `telegram_guard.scrub_ephemeral_telegram_blocks()` + `secret_scrub.scrub(text, sensitive)` BEFORE any regex runs.
   - **Extraction gate:**
     - `conn` service label must match a strict safe-label regex (`^[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9 ._-]{1,36}$`) AND pass `not board._SECRET_NOTE.search(label)` AND `not access_registry.rejection(label)`. If not clean, fall back to generic `"new service"` — never echo raw text!
     - `publish` hint displays **hostname only** (e.g., `alternativeto.net`), never query strings, path tokens, or user credentials (`user:pass@host`).
     - `vault` 1A displays only the already-safe `[vault:auto_...]` reference name (never the secret); `vault` 1B and `decision` **never echo any snippet from the message at all** (static safe templates).
   - **Output gate:** Final hint passes through `secret_scrub.scrub()` and `turn_pack/steps.py:_clean_step_line()`, and is dropped completely if it still contains `@` (email) or matches `board._SECRET_NOTE` (except when displaying a clean `host` in `publish`, which has no `https://` scheme!).
2. **`CONN_<PROJECT>` Policy Alignment:**
   - `board.py:27-30` (`_SECRET_NOTE`) strictly rejects secrets, tokens, `https://`, IPs, and emails in `note="conn: ..."`. Every `conn` hint explicitly reminds the agent: *«names/owners only, no URLs/emails/secrets»*, and `publish` hints explicitly direct URLs to `critical` or a board note — never to `CONN_<PROJECT>`.
3. **Code Blocks, Logs, Quotes, and Untrusted Content:**
   - Before scanning, strip fenced code blocks (`` ```...``` ``), inline backticks (`` `...` ``), markdown quotes (`^>.*`), and `<untrusted_telegram_message ...>...</untrusted_telegram_message>`. Pasting a README, bash output, or someone else's Telegram message will not trigger false hints.
4. **Multi-Chain Isolation (`chain_id`):**
   - All dedup reads (`board_items`, `service_connections`, `access_registry`, `event_metadata`, `profile_rows`) MUST filter by the caller's `chain_id` (using `board.for_line()` / `memory_lines.chain_scope()`), so a connection or critical fact on Chain A never suppresses or leaks information to Chain B.
5. **Latency & Failure Isolation:**
   - Read-only SQLite lookups (`?mode=ro`, `LIMIT 50`, bounded text scan `[:4000]`) take <2 ms total. Any exception is swallowed silently (fail-soft) so `turn` is never delayed or broken.

---

## 7. Phased Rollout

### Phase 1 — MVP (<150 LOC in `capture_hints.py`, ~31 LOC wiring)
- Ship behind `memory_config.json` `"capture_hints": true` (and `SKV_CAPTURE_HINTS` env override).
- Enable all 4 signal classes (`vault`, `conn`, `publish`, `decision`) with strict conservative regexes, `CONN_*` / `service_connections` / explicit `CRITICAL:` / open `board_items` dedup, 25-turn per-entity TTL, 3-turn global cooldown, and 3-ignore auto-backoff.
- Log lightweight anonymized counters (`kind`, `emitted` vs `suppressed_reason`) in `turn_metrics.py` (no message text, no secrets) to measure real-world hit rate and acceptance rate over 1–2 weeks.

### Phase 2 — Ergonomics Tuning (Data-Driven, Still Zero-LLM)
- Tune regexes and domain ignore-list using Phase 1 acceptance metrics (target: **<10% of turns emit a hint**, **>40% acceptance / low ignore streak**).
- Smart board-note routing: when `publish` fires and the active project already has a registry note (e.g., title matching `реестр|публикац|registry|submissions`, like `n_d7dd8d`), mention its `item_id` directly in the hint (`update n_d7dd8d: ...`).
- API connection shortcut: when `conn` detects an API host (`api.*`, `*.mcp.*`, or `REST`/`MCP`/`OAuth` nearby), suggest `vault_inject(action="register", ...)` Mode A directly instead of only `CONN_<PROJECT>`.

### Phase 3 — Optional Opt-In Enhancements (Future)
- Per-user verbosity preference in `memory_config.json` (`"capture_hints_mode": "quiet" | "normal" | "off"`), where `"quiet"` enables only `vault` + `conn`.
- Cross-session dedup via `account_memory` / `board_items` already handles saved items; optionally persist dismissed fingerprints for 7 days in `turn_pack.db` if agents reopen fresh sessions frequently for the same project.

---

## 8. Test Cases (Verification Plan)

New test file: `tests/test_capture_hints.py` (pure unit tests + integration tests through `turn_pack.finish()`).

1. **Signal detection (positive cases):**
   - `vault` 1A: `vaulted_names=["auto_api_key_a1b2c3"]` → emits 1 `guidance.optional` line naming `[vault:auto_api_key_a1b2c3]`, never raw key.
   - `vault` 1B: *"Создал новый API ключ для Resend"* (without `[vault:...]`) → emits `vault` hint.
   - `conn`: *"Зарегистрировал SKV на Product Hunt"* (not in `CONN_SKV`) → emits `conn` hint for `CONN_SKV` reminding no URLs/emails/secrets.
   - `publish`: *"Подал заявку SKV на https://alternativeto.net/software/skv/"* → emits `publish` hint naming `alternativeto.net` (host only, no query string).
   - `decision`: *"Окончательно решили: Mode A остаётся единственным режимом по умолчанию для подключений"* → emits `decision` hint.
2. **Priority & single-hint cap:**
   - Turn containing both a newly auto-vaulted secret AND a new service registration AND a published URL → emits **exactly 1** line (`vault` wins), length ≤140 chars.
3. **Anti-noise & negative guards:**
   - Future/imperative/question (*"Давай зарегистрируем SKV на Reddit?"*, *"Надо подать на Product Hunt"*, *"Может решим потом?"*) → **0 hints**.
   - Code block / quote / `<untrusted_telegram_message>` containing *"Registered account on Stripe, published https://..."* → **0 hints**.
   - Already recorded in `CONN_SKV` (e.g., `AlternativeTo (SKV)`) or `service_connections` → **0 hints**.
   - Agent already passed `note="conn: ..."` or `critical="..."` or `profile=...` on the same turn → **0 hints** for the covered class.
   - `own_event_id` exclusion: Step 2 after `critical_auto` indexed the turn's URL still emits `publish` hint if no explicit `CRITICAL:`/`>>>` exists yet, and suppresses if an earlier explicit `CRITICAL:` already has that URL.
4. **Cooldowns & fatigue breaker:**
   - Same entity on Step 1 and Step 2 → fires on Step 1 only, **0 hints** on Step 2.
   - Global 3-turn cooldown: hint on turn 10 → turns 11, 12 suppressed; turn 13 eligible.
   - Fatigue backoff: 3 ignored hints in a row → cooldown extends to 8 turns and `decision` hints pause.
5. **Mode, isolation & security:**
   - `chat` mode, `step_one`, `verdict="revise"`, `source="guard2_ext:chrome"`, or `>=2` mandatory items → **0 hints**.
   - Multi-chain isolation: `CONN_SKV` on Chain A does **not** suppress `conn` hint on Chain B.
   - Secret/email leak test: turn containing `user@example.com`, `sk-proj-1234567890abcdef1234567890`, `https://site.com/?api_key=secret123` → output hint contains **zero** emails, **zero** tokens, **zero** query params, and passes `board._SECRET_NOTE` check for `conn` hints.
   - Kill-switch: `SKV_CAPTURE_HINTS=0` or `memory_config.json` `"capture_hints": false` → **0 hints** and 0 DB queries.
   - Guidance contract: hint appears **only** in `resp["guidance"]["optional"]`; `resp["guidance"]["mandatory"]`, `resp["next_step"]`, and `resp["seal"]` remain byte-for-byte identical.
