# План масштабирования SKV Network: 100 → 1 000 → 10 000 → 100 000+ пользователей

> **Принцип архитектуры:** в SKV уже заложена сильнейшая основа для масштабирования — **per-user SQLite + per-user HNSW**. Это естественный шардинг с нулевой сетевой задержкой, строгой изоляцией данных и дешёвым железом. Вместо преждевременного переезда в распределённый Postgres/Qdrant и Kubernetes мы **убираем общие точки контеншена**, доводим один сервер до стабильной ёмкости **10 000 пользователей** и на следующем шаге клонируем его в независимые **«соты» (cells)** за тонким stateless-роутером.

---

## 1. Текущие узкие места (по реальной кодовой базе)

### 1.1. Хранилище: перегруженный `shared_master.db` и антипаттерны SQLite
* **Хорошая часть (оставляем):** персональная память уже разделена по файлам `/data/skv/metadata_store/<account>.db` (`src/app/multi_tenant_store.py`, `src/app/account_memory.py`, `src/app/search_v2.py`) и отдельным индексам `/data/skv/hnsw_mml12/<account>.hnsw` (`src/app/semantic.py`).
* **Точка контеншена №1 — монолитный `shared_master.db`:** в один SQLite-файл одновременно пишут и читают совершенно разные подсистемы:
  * аутентификация и ключи (`users`, `user_api_keys`, `url_tokens` в `src/app/api_keys.py`, `src/app/v7_auth.py`),
  * публичные кубы и голосования (`cubes_new` в `src/app/routers/v7_cubes.py`),
  * Vault с `PRAGMA secure_delete=ON` (`vault_secrets`, `vault_log`, `vault_reveals` в `src/app/vault.py`),
  * Telegram MTProto state/сессии (`src/app/telegram_store.py` через `vault._db()`),
  * Joint Projects (`jp_projects`, `jp_members`, `jp_events`, `jp_audit` в `src/app/joint_projects.py`),
  * метаданные общих кубов (`event_metadata` в `src/app/multi_tenant_store.py`).
  * Рядом лежит россыпь мелких глобальных БД (`waitlist.db`, `q2s_cache.db`, `consult_ledger.db`, `const_bind.db`, `duty_rules.db`, `cube_reminder_core.db`, `cube_harvest.db`, `search_as_stats.db`).
* **Лишние открытия и lock-шторм на hot-path:**
  * `src/app/v7_auth.py` (`V7AuthMiddleware._lookup_user`) на **каждый** запрос к `/api/v7/*` синхронно внутри ASGI event loop открывает новое соединение `sqlite3.connect(KEYS_DB, timeout=5)` и вызывает `PRAGMA journal_mode=WAL` (`api_keys.configure_key_conn`). Положительного кэша в middleware нет — `_USER_STALE` в `api_keys.py` срабатывает только *после* lock error.
  * Далее на том же запросе ключ повторно проверяется в `shared_master.db` в `memory_lines_mw` (`src/app/main.py:368`), `joint_record_mw` (`src/app/routers/v7_joint.py:115`) и `room/bridge.py:95`.
  * `MultiTenantMetadataStore.write_metadata` (`src/app/multi_tenant_store.py:46-70`) открывает SQLite **3 раза на одну запись** (`_init_table`, `INSERT`, `_fts_insert`) и дергает `PRAGMA journal_mode=WAL` на каждом чтении и записи (проверка/установка WAL требует write-lock).
  * Нет единой фабрики подключений с `busy_timeout`: в части модулей таймаут не задан или занижен (`passage_rr.py:35`, `turn_layer.py:467` — 3 s, `turn_metrics.py:28` — 50 ms).
* **Сканы `O(N_users)` по всему каталогу:** `account_memory.py:227` (`build_pending_vectors`), `memory_export.py:642` (`run_due_backups`) и `chain_skills.py:522` обходят `os.listdir("/data/skv/metadata_store")` и открывают по очереди каждый `*.db`. При тысячах пользователей это убивает IOPS.

### 1.2. Один контейнер / один воркер FastAPI и in-process состояние
* `deploy/skv_api.run.sh` запускает **один процесс** `uvicorn app.main:app --host 0.0.0.0 --port 8000 --timeout-keep-alive 75` (без `--workers`).
* **Просто добавить `--workers 4` сейчас нельзя** — в памяти процесса живут неразделяемые синглтоны и фоновые потоки:
  * `GLOBAL_MEMORY_BUFFER` (`src/app/routers/v7/buffer.py`, сбрасывается в `/data/skv/chrono_buffer` по `SIGTERM` в `src/app/main.py:15` — воркеры перезапишут файл друг другу),
  * in-memory rate-лимитеры: `_rate_limits` (`main.py:301`), `_WAITLIST_RL` (`viral_safeguards.py:39`), `_RATE` (`joint_projects.py:22`), `_NUDGE` (`room/bridge.py:40`),
  * фоновые daemon-потоки внутри API: `startup.py:_start_daily_backup_loop()`, `demo_sandbox.start_wipe_thread()`, `account_memory._ensure_batch_thread()` (при 4 воркерах все 4 одновременно запустят бэкапы и пересборку векторов),
  * `semantic.IndexStore` (`src/app/semantic.py:189`) кэширует HNSW в памяти и целиком перезаписывает `.hnsw` через `os.replace` без межпроцессной блокировки (два воркера потеряют параллельные записи одного пользователя),
  * веса `FastEmbed` (`mml12` ~0.77 GB RSS на процесс; 4 воркера съедят ~3.1 GB RAM только дублями модели).

### 1.3. Конкурентность публичного MCP-сервера
* `skv-mcp-public.service` (`mcp/mcp_skv.py:4575`) — **один процесс uvicorn** на порту `8765`. Streamable HTTP уже работает в stateless-режиме (`SKV_MCP_STATELESS=1`), а `/sse` + `/messages/` держат состояние сессий в памяти этого процесса.
* **Блокировка event loop (`mcp/auth_asgi.py:55-72, 210`):** `_path_key_valid(pkey)` для URL-ключей `/mcp/k/<key>/` вызывает синхронный `urllib.request.urlopen(..., timeout=10)` прямо в `async def __call__`. Поскольку 401 не кэшируется (`mcp/key_ok_cache.py`), любой cache miss или поток невалидных ключей **замораживает весь MCP-сервер** на время HTTP-проверки.
* **Узкий транспортный пул (`mcp/transport.py:31-40`):** один синхронный `httpx.Client` с `max_keepalive_connections=8` на всех пользователей. Один `turn` делает ~10 последовательных вызовов к `skv_api` (`main.py:325`), а синхронные `@mcp.tool()` ограничены стандартным threadpool anyio (40 потоков) — при >40 одновременных `turn` образуется очередь.
* **Плюс текущей реализации:** `SKV_NO_LOCAL_EMBEDDER=1` (`src/app/semantic.py:60`) уже выносит эмбеддинги из MCP на API.

### 1.4. Эмбеддинги, HNSW и reranker на CPU
* ONNX-модель `mml12` (`src/app/semantic.py`) крутится в процессе `skv_api` и делит CPU с обработкой HTTP.
* Каждая запись (`account_memory.py:206 -> semantic.add_event_now`) синхронно считает эмбеддинг и **полностью перезаписывает файл `<user>.hnsw` на диск** (`IndexStore.save`). У активного пользователя с 10k событий это 15–20 MB записи на SSD на каждый `turn`.
* Кэш `IndexStore.cache` (`semantic.py:221`) — это **FIFO на 60 записей** (даже не LRU). Как только одновременно активны >60 пользователей, начинается постоянная выгрузка и чтение `.hnsw` с диска (cache thrashing).
* `src/app/passage_rr.py` (лексический window-reranker) сам по себе лёгкий, но на каждый поиск открывает отдельное SQLite-соединение без WAL/timeout и читает `raw_dialogue` топ-20 событий, а на холодном кэше `base_lang()` вычитывает 400 диалогов целиком.

### 1.5. Бэкапы и Telegram MTProto
* **Монолитные бэкапы (`ops/nightly_backup.sh`, `ops/offsite_drive.sh`):** каждую ночь в 03:30 MSK скрипт делает полный `sqlite3.backup()` всех `*.db`, запускает остаточный `pg_dump`, пакует `/data/skv/hnsw` (хотя живой индекс уже в `hnsw_mml12`), шифрует один гигантский `.tar.gz.gpg` в один поток, хранит 3 копии локально и грузит монолит в Google Drive. При 1k юзеров (~10 GB) это 30 GB локально и риск таймаута Drive; при 10k (~100 GB) схема ломается полностью.
* **Telegram MTProto (`src/app/telegram_worker.py`):** грамотно сделан on-demand (`receive_updates=False`, `idle_ttl_s=60`, fail-closed proxy), но при росте все пользователи пойдут через один `SKV_TG_PROXY_URL` (риск `FLOOD_WAIT` по IP) и один `shared_master.db` (с `secure_delete=ON`).

### 1.6. `nginx-proxy` и выдача статики
* HTML-лендинги (`/`, `/guide`, `/connect`, `/features`, `/integrations`) и иконки отдаются прямо из единственного процесса FastAPI (`src/app/main.py:61, 254-272`), причём `SecurityHeadersMiddleware` (`main.py:218-225`) принудительно ставит им `Cache-Control: no-cache, no-store` — любой вирусный всплеск на главную бьёт в Python!
* В `nginx-proxy` длинные соединения `/mcp` (`proxy_read_timeout 3600s`, `proxy_buffering off` в `deploy/nginx_vhost_skv.network.proposed`) быстро съедают дефолтный лимит `worker_connections 1024` (~500 одновременных SSE-клиентов = потолок).
* `ops/skv_hold.py` (порты 8790/8791) отлично скрывает плановые рестарты, но при реальном падении под нагрузкой удерживает соединения до 90 с, накапливая очередь.

---

## 2. Фаза 1 (0 → 1 000 активных пользователей): Zero-Rewrite на текущем VPS

**Бюджет:** текущий VPS (~$15–30/мес, 4 vCPU / 8 GB RAM / NVMe) + Cloudflare Free ($0) + R2/B2 (~$1–2/мес).  
**Цель:** ×10 пропускной способности за 1–2 дня точечных правок без смены БД и архитектуры.

### 2.1. SQLite: единые PRAGMA и отказ от лишних подключений
1. Создать единый helper `connect_db(path, readonly=False, busy_ms=10000)` и использовать его везде (включая `passage_rr.py`, `turn_layer.py`, `waitlist.db`, `v7_auth.py`):
   ```sql
   PRAGMA busy_timeout = 10000;
   PRAGMA synchronous = NORMAL;       -- безопасно в WAL, в 3-5x быстрее fsync
   PRAGMA temp_store = MEMORY;
   PRAGMA cache_size = -8000;         -- 8 MB на user DB (-32000 для shared_master.db)
   PRAGMA mmap_size = 67108864;       -- 64 MB mmap на чтение
   ```
2. **Убрать `PRAGMA journal_mode=WAL` из hot-path** (`multi_tenant_store.py:53,92,122`, `api_keys.py:115`) — ставить `WAL` ровно один раз при создании БД или миграции.
3. Слить 3 открытия БД в `MultiTenantMetadataStore.write_metadata` в одну транзакцию (таблица создаётся один раз по кэшу инициализированных путей `set[str]`, затем `INSERT` + `_fts_insert` в одном `conn`).
4. **Кэш аутентификации в `V7AuthMiddleware`:** добавить in-memory TTL-кэш на 60 s (`hash_key(token) -> (user_id, chain_id, key_name, bound_project_id)`), класть результат в `scope["state"]["auth"]` и переиспользовать его в `memory_lines_mw`, `joint_record_mw` и `room/bridge.py`. Снижает число обращений к `shared_master.db` в **3–4 раза** на каждый запрос. (Отрицательные ответы не кэшировать; при `revoke`/`rotate` сбрасывать локально).

### 2.2. Безопасное распараллеливание процессов и воркеров
Перед включением нескольких воркеров `uvicorn` разделяем роли на том же VPS:
1. **Вынести эмбеддер в отдельный локальный сервис `skv_embed`** (`127.0.0.1:8001`, 1 процесс, 1 копия `mml12` ~0.77 GB RAM, `ONNX intra_op_num_threads=2`, микробатчинг 16–32 текста). `skv_api` уже поддерживает этот режим флагом `SKV_NO_LOCAL_EMBEDDER=1` (`src/app/semantic.py:63`).
2. **Вынести все фоновые циклы в один процесс `skv_worker`:** в контейнерах `skv_api` выставить `SKV_DISABLE_BACKUP_LOOP=1`, `SKV_NO_BATCH=1`, отключить `demo_sandbox` wipe и `purge_forgotten` — всё это крутится ровно в одном экземпляре `skv_worker`.
3. **Заменить синхронную перезапись `.hnsw` в `skv_api`:** `account_memory.py` синхронно пишет событие в SQLite + FTS5 (поиск сразу работает!) и ставит `event_id` в таблицу/очередь на индексацию; `skv_embed`/`skv_worker` обновляет `<user>.hnsw` под файловым `flock` и сохраняет на диск батчами (например, раз в 10 событий или 15 с). В `semantic.IndexStore` заменить FIFO-кэш на **LRU на 200–300 записей** (read-only в API с проверкой `mtime`).
4. **После пунктов 1–3 безопасно включить `uvicorn --workers 2..4` для `skv_api`** (при отключённом/вынесенном `GLOBAL_MEMORY_BUFFER` и выносе IP rate-limit в nginx).
5. **Починить конкурентность MCP (`mcp/`):**
   * в `mcp/auth_asgi.py:210` вынести `_path_key_valid()` из event loop (`await asyncio.to_thread(_path_key_valid, pkey)` или `httpx.AsyncClient`),
   * в `mcp/transport.py:38` увеличить пул до `max_keepalive_connections=64, max_connections=128`,
   * поднять лимит потоков anyio при старте `mcp_skv.py` (`total_tokens = 120`) или поднять 2 процесса `skv-mcp-public` за nginx (Streamable HTTP stateless балансируется round-robin, `/mcp/sse` + `/mcp/messages/` привязать к `ip_hash` или одному выделенному инстансу).

### 2.3. Cloudflare + `nginx-proxy`
* Поставить **Cloudflare Free** перед `skv.network`:
  * Cache Rules для `/`, `/guide`, `/connect`, `/features`, `/integrations`, `/privacy`, `/security`, `/media/*`, `/favicon.*` — кэш на Edge на 1–24 часа (в `main.py` убрать `no-store` с публичных лендингов, оставив `no-store` только для `/profile`, `/s/*`, `/api/*`, `/mcp*`).
  * Bypass Cache для `/api/*`, `/mcp*`, `/profile`, `/s/*`.
  * Для `/mcp/sse` добавить SSE keep-alive комментарий `: ping\n\n` раз в 25 секунд (Cloudflare рвёт idle-соединения через 100 с).
* В `nginx-proxy`:
  * применить `deploy/nginx_viral_safeguards.conf` (прямая отдача `/media/*` с Range и `503.html`),
  * поднять `worker_connections 4096;` и `worker_rlimit_nofile 16384;`,
  * перенести базовый rate-limit в nginx `limit_req_zone`: жёсткий для `/api/v7/auth/*`, `/api/waitlist`, `/mcp/k/demo/` (`5r/m` burst 10), мягкий для аутентифицированных `/api/v7/*` и `/mcp`.

### 2.4. Гигиена бэкапов
* Убрать устаревший `pg_dump` из `ops/nightly_backup.sh` и **не включать `.hnsw` в бэкап** (векторы уже лежат в таблицах `pvec_mml12` внутри SQLite; HNSW — производный кэш).
* Перевести ночные бэкапы на **инкрементальный `restic`** (AES-256 + дедупликация блоков) в Cloudflare R2 / Backblaze B2 (~$0.015/GB/мес).
* Повесить **Litestream** на `shared_master.db` — непрерывный стриминг WAL в R2 (RPO ~1–5 с вместо 24 часов, без ночных спайков нагрузки).

---

## 3. Фаза 2 (1 000 → 10 000 активных пользователей): Один мощный узел («Прототип соты»)

**Железо:** 1 выделенный сервер (например, Hetzner AX42 / CCX33: 8c/16t Ryzen, 64 GB RAM, 2×512 GB NVMe RAID-1) — **~$60–120/мес** включая R2-бэкапы и TG-прокси.  
**Цель:** отточить чистую архитектуру одного 10k-узла, чтобы в Фазе 3 клонировать её без переделок.

### 3.1. Точные триггеры перехода с Фазы 1 на Фазу 2
Переезжаем, когда **любой** из показателей держится >3 дней подряд (или 2 сразу в пике):

| Метрика | Порог перехода | Что сигнализирует |
|---|---|---|
| `p95` latency `POST /api/v7/agent/turn` | `> 800 ms` | Не хватает CPU/I/O или очередь на эмбеддингах |
| `p95` latency `memory_search` | `> 400 ms` | Thrashing HNSW-кэша или контеншен SQLite |
| `database is locked` на `shared_master.db` | `> 0.1%` запросов или `busy_wait > 100 ms` | Один SQLite-writer на глобальные таблицы исчерпан |
| CPU load / RAM | `> 70%` vCPU в пике или `> 75%` RAM | ONNX + LRU HNSW упёрлись в VPS |
| Активные пользователи / файлы | `> 1 000–1 500` активных `.db` | Плоский каталог и scan-задачи начинают тормозить |
| Длительность бэкапа / MCP коннекты | `restic > 30 мин` или `> 800` активных MCP | Пора выделять I/O и async MCP |

### 3.2. Разделение Hot Control DB и Per-User SQLite шардов
* **Global/Hot таблицы выносим из `shared_master.db` в локальный PostgreSQL 16** (на этом же узле, 4–8 GB `shared_buffers`):
  * `users`, `user_api_keys`, `url_tokens`, `waitlist`,
  * `jp_projects`, `jp_members`, `jp_events`, `jp_audit`,
  * `cubes_new`, `vault_secrets`, `vault_log`, `vault_reveals`, `tg_accounts`,
  * плюс компактная таблица `bg_jobs` (замена всем `os.listdir`-сканам!).
  * Объём всех этих метаданных на 10 000 пользователей — **< 500 MB** (100% в RAM), конкурентные записи больше никогда не блокируют чтение ключей.
* **Per-user SQLite шарды остаются на локальном NVMe**, но перекладываются из плоского каталога в 2-уровневое дерево:
  `/data/skv/shards/<sha256(user_id)[:2]>/<account>.db` (256 папок × ~40 файлов — быстрый `stat`/`readdir` и быстрый `restic`).
* **Ноль `os.listdir` в рантайме:** планировщик бэкапов (`memory_export`), `forget`-очистка и `pending_vectors` берут конкретных `user_id` из индексированных таблиц в Control DB, а не обходят 10 000 файлов.

### 3.3. Очередь тяжёлых задач (без Kafka и RabbitMQ)
Ставим лёгкий **Redis (256–512 MB RAM)** — он сразу решает 3 задачи: (1) общий auth-кэш + мгновенная pub/sub-инвалидация при `revoke` ключей между воркерами, (2) распределённый rate-limit (замена `_rate_limits` в `main.py`), (3) очередь задач (`arq` / Redis Streams) с двумя приоритетами:
* **Очередь `high` (latency-sensitive):**
  * `embed_batch`: микробатчи по 32–64 новых события на 1–2 воркера `skv_embed` (throughput ONNX вырастает в 4–6× по сравнению с одиночными вызовами) → запись в `pvec_mml12` и батчевый flush `<user>.hnsw` (раз в 30 с или 20 событий, с LRU-кэшем на 1 000 индексов в RAM).
* **Очередь `low` (фоновые и тяжёлые):**
  * L1/L2 суммаризация и ревизия профиля,
  * `memory_export` + загрузка в Google Drive (`run_due_backups`),
  * `import_dialogs` (парсинг больших дампов),
  * `forget` purge.
* **Изоляция Telegram MTProto (`skv_tg_worker`):**
  * отдельный процесс/контейнер, не разделяющий event loop с `skv_api`,
  * жёсткий `asyncio.Semaphore` на число одновременно открытых Telethon-клиентов,
  * **пул egress SOCKS5-прокси** с детерминированной привязкой `proxy = proxies[hash(user_id) % N]` (один пользователь стабильно выходит с одного IP — Telegram это любит, а нагрузка размазана по пулу, чтобы избежать `FLOOD_WAIT`).

### 3.4. Полностью асинхронный MCP-слой
* Перевести `mcp/transport.py` на `httpx.AsyncClient` с общим пулом (`max_connections=500`, `max_keepalive_connections=100`) и `async def` обработчики тулов.
* Запускать **2–4 процесса `skv-mcp-public`** за локальным nginx (4–8 воркеров `skv_api` позади).
* Ожидаемая ёмкость одного узла Фазы 2: **10 000 активных пользователей**, ~200–400 RPS на API, ~2 000–3 000 одновременных MCP-соединений с запасом по CPU ≥ 40%.

---

## 4. Фаза 3 (10 000 → 100 000+ пользователей): Клеточная архитектура («Соты»)

Когда первый узел Фазы 2 подходит к 7–8k активных пользователей (или 65% CPU/NVMe), мы **не строим монолитный кластер БД** — мы замораживаем узел как **`cell-01`** и добавляем рядом `cell-02`, `cell-03`, ..., `cell-10` за тонким stateless-роутером.

### 4.1. Схема клеточной архитектуры

```text
                      AI Agents (MCP / REST) & Web Users
                                      |
                                      v
                    +-----------------------------------+
                    |    Cloudflare Edge (CDN / WAF)    |
                    |  Static/Landing cached on Edge    |
                    +-----------------+-----------------+
                                      |
                                      v
           +-----------------------------------------------------+
           |     Stateless Edge Routing Layer (2x Active-Active) |
           |  1. Fast-path: parse key prefix sk_c04_... -> cell  |
           |  2. Fallback: local 60s cache -> Control Plane      |
           |  3. On X-SKV-Redirect-Cell: refresh cache & retry   |
           +-------+------------------+------------------+-------+
                   |                  |                  |
        +----------+                  |                  +------------+
        v                             v                               v
+-------------------+   +---------------------------+   +-------------------+
|  CELL 01 (10k u)  |   |   Global Control Plane    |   |  CELL 10 (10k u)  |
|  Hetzner AX42     |   |   (HA Postgres, 2 nodes)  |   |  Hetzner AX42     |
|-------------------|   |---------------------------|   |-------------------|
| nginx -> MCP x2   |   | - user_directory (cell_id)|   | nginx -> MCP x2   |
| skv_api x4-8      |   | - key_directory (hash)    |   | skv_api x4-8      |
| Redis (local)     |<--+ - public_cubes_catalog    +-->| Redis (local)     |
| embed/queue/tg    |   |   (async RO mirror 60s)   |   | embed/queue/tg    |
| NVMe:             |   | - joint_registry & audit  |   | NVMe:             |
|  shards/<h>/u.db  |   +---------------------------+   |  shards/<h>/u.db  |
|  hnsw_mml12/      |                 ^                 |  hnsw_mml12/      |
|  cubes_mirror.db  |                 |                 |  cubes_mirror.db  |
+---------+---------+                 |                 +---------+---------+
          |             Cross-cell Joint Search                   |
          |       (parallel mTLS RPC, <=5 cells, no 2PC)          |
          +-----------------------<=======>-----------------------+
          |                                                       |
          v                                                       v
    R2/S3: /cell-01/ (Litestream + Restic)             R2/S3: /cell-10/
```

### 4.2. Как пользователь привязывается к соте (Cell Pinning)
1. **Least-Loaded Placement (НЕ consistent hashing):** при регистрации `POST /api/v7/auth/register` Control Plane выбирает соту с наименьшим числом активных пользователей ниже soft-cap (например, 9 000) и навсегда записывает `user_directory(user_id, email, cell_id, state='active', epoch=1)`. Добавление `cell-11` не вызывает перетасовку старых пользователей!
2. **Трюк с префиксом ключа (`O(1)` Zero-Lookup Routing):** новые API-ключи выпускаются с подсказкой соты в префиксе: `sk_c04_<random>` (и `skurl_c04_<random>`).
   * Edge Router читает `c04` из `Authorization: Bearer` или пути `/mcp/k/sk_c04_.../` и сразу проксирует в `cell-04` **без единого запроса к Control Plane**.
   * Старые ключи без префикса (`sk_...`) резолвятся через 60-секундный кэш Edge Router → `key_directory` в Control Plane.
   * Если пользователь позже переехал с `cell-04` на `cell-09`, ключ менять **не нужно**: `cell-04` знает, что пользователь уехал, возвращает внутренний ответ `X-SKV-Redirect-Cell: c09`, Edge Router обновляет кэш для этого `key_hash` и прозрачно повторяет запрос на `cell-09`.
3. **Малый blast radius:** отказ железа на `cell-04` затрагивает ≤10% сети; остальные 9 сот продолжают работать без деградации.

### 4.3. Joint Projects и общие кубы между сотами (БЕЗ распределённых транзакций / 2PC)
Текущий дизайн `src/app/joint_projects.py` идеально ложится на клеточную архитектуру: каждый участник (макс. 5 человек) пишет только в **свою** память своим `project_key`, а `jp_events` хранит лишь указатели `(project_id, user_id, chain_id, event_id, sha)`.

* **Joint Projects (Transactional Outbox + Scatter-Gather):**
  1. Метаданные проектов (`jp_projects`, `jp_members`, `jp_events`, `jp_audit`) живут в **Global Control Plane** (крошечный объём: тексты диалогов туда НЕ попадают).
  2. **Запись (`turn` / `remember`):** происходит **100% локально** в соте участника. В ту же SQLite-транзакцию пишется строка в локальную таблицу `jp_outbox(project_id, user_id, chain_id, event_id, sha)`. Фоновый релей соты за 50–200 ms идемпотентно (`INSERT OR IGNORE`) доставляет её в Control Plane. Если Control Plane моргнул — память пользователя всё равно сохранена, релей дошлёт позже. **Никакого 2PC.**
  3. **Поиск (`POST /api/v7/joint/search`):** сота вызывающего запрашивает в Control Plane список активных `(user_id, cell_id, event_id, sha)` для проекта (мгновенная проверка `revoke`/`leave` сохраняется!). Группирует `event_id` по `cell_id` (не более 5 участников → не более 1–5 сот) и делает **параллельный внутренний mTLS RPC** `POST /internal/cell/fetch_events` с жёстким таймаутом 1.5 s.
  4. **Graceful degradation:** если одна сота недоступна, поиск возвращает результаты доступных участников с флагом `partial: true`, маскирует секреты и пишет запись в `jp_audit`.
* **Публичные кубы (`cubes_new`, включая `CUBE 00–05`):**
  * 99.9% операций с публичными кубами — чтение.
  * Все записи (`cube_create`, `vote`, `supersede`, `court`) идут в канонический **Global Control Plane**.
  * Каждая сота держит **локальную read-only реплику** `public_cubes_mirror.db` (+ локальный HNSW по кубам), подтягивая инкрементальную дельту по `updated_at` раз в 30–60 секунд. Чтение конституции и поиск по кубам происходят локально за `< 1 ms` даже при временной недоступности Control Plane.

### 4.4. Zero-Downtime миграция пользователя между сотами (Live Move)
Поскольку вся память пользователя — это один SQLite-файл + горстка строк в `vault`/`keys`, перенос между `cell-A` и `cell-B` выполняется в 4 шага с паузой записи **< 1–2 с**:
1. **Online Pre-copy:** `cell-A` снимает консистентный снапшот `<user>.db` через SQLite Backup API и стримит его на `cell-B` + переносит строки `vault_secrets` (ciphertext; master key версионирован через общий KMS/vault key) и метаданные ключей. Пользователь продолжает работать на `cell-A`.
2. **Delta Catch-up:** `cell-A` докатывает новые строки, появившиеся за время копирования (по `rowid` / WAL-инкременту), пока дельта не станет < 1 MB.
3. **Brief Hold & Atomic Cutover (≤ 1.5 s):**
   * Control Plane ставит `user_directory.state = 'migrating'`.
   * `cell-A` удерживает входящие записи пользователя в коротком hold-буфере (по аналогии с существующим `ops/skv_hold.py`, до 5 s), ждёт завершения активных транзакций, делает финальный sync + сверку `sha256` и `max(rowid)` на `cell-B`.
   * Control Plane атомарно переключает `cell_id = cell-B, state = 'active', epoch += 1` и рассылает инвалидацию в Edge Routers.
   * `cell-A` возвращает удерживаемые запросы с `X-SKV-Redirect-Cell: cell-B` — роутер переигрывает их на `cell-B`, клиент не видит ни одной 5xx.
4. **Quarantine & GC:** старая копия на `cell-A` хранится в read-only карантине 24 часа (мгновенный откат при аномалии), затем удаляется. Индекс `.hnsw` прогревается на `cell-B` из `pvec_mml12` сразу после pre-copy (до cutover).

### 4.5. Юнит-экономика на 100 000 активных пользователей (10 сот × 10k)

| Компонент | Конфигурация | Стоимость / мес |
|---|---|---|
| **10 сот (Cells)** | 10 × dedicated 8c/16t, 64 GB RAM, 2×512 GB NVMe (Hetzner AX42 / аналог) | ~$650 |
| **Edge Routing Layer** | 2 × VPS (4 vCPU, Active-Active) + Cloudflare Pro | ~$60 |
| **Global Control Plane** | HA PostgreSQL (Primary + Standby, 4c/16GB NVMe) | ~$100 |
| **Бэкапы (R2 / B2)** | ~1 TB дедуплицированных данных (restic + Litestream) | ~$20 |
| **Мониторинг + TG-прокси** | 1 × Prometheus/Grafana/Loki узел + пул ISP SOCKS5-прокси | ~$170–250 |
| **ИТОГО на 100 000 юзеров** | | **~$1 000–1 080 / мес** |

* **Себестоимость:** **~$0.010–0.011 (≈ 1 цент) на активного пользователя в месяц** (~$100–120 на блок в 10 000 пользователей; с двойным запасом мощности — ~2 цента/юзер/мес).
* При добавлении соты масштабирование строго линейное: `+$65–90/мес` за каждые следующие 10 000 пользователей.

---

## 5. Чего НЕ переинжиниривать раньше времени + Экстренный план на случай вирусного поста

### 5.1. Список «НЕ делать раньше времени» (Anti-Overengineering)
1. **НЕ переносить пользовательскую память из per-user SQLite в общий PostgreSQL / Citus / Qdrant.** Per-user SQLite на локальном NVMe даёт <1 ms на запрос, бесплатную изоляцию, мгновенный экспорт/удаление аккаунта и готовую схему шардирования. В Postgres в Фазе 2–3 уходят *только* глобальные метаданные.
2. **НЕ внедрять Kubernetes, Istio, Service Mesh, Kafka или RabbitMQ** до >100k пользователей. Systemd/Docker Compose + Ansible-плейбук поднимают новую соту за 5 минут с нулевым операционным оверхедом.
3. **НЕ писать 2PC / Saga / распределённые транзакции для Joint Projects.** Локальный commit + Outbox + Scatter-Gather по ≤5 сотам проще, надёжнее и сохраняет полную автономность соты.
4. **НЕ арендовать GPU для эмбеддингов** до >50–100k активных пользователей. `mml12` в ONNX на современном Ryzen с батчингом 32–64 легко обрабатывает сотни текстов/сек на CPU, сохраняя себестоимость ~1 цент/юзер.
5. **НЕ строить Active-Active Multi-Region** без реального регуляторного требования (EU/US residency). В Фазе 3 клеточная архитектура и так позволит размещать новые соты в другом регионе (`cell-us-01`, `cell-eu-01`) без изменения кода.
6. **НЕ писать собственный векторный движок:** связка `search_v2` (FTS5) + `hnswlib` (с батчевым flush и LRU) закрывает задачу с минимальной сложностью.

### 5.2. Экстренный плейбук: если завтра выстрелит вирусный пост (5 шагов)
1. **Зафиксировать входной шлюз (уже есть в коде):** проверить, что в `/root/skv_api.env` включён `SKV_DAILY_SIGNUP_LIMIT=200` (при шквале снизить до `100` — `src/app/viral_safeguards.py` отдаст чистый `429` и соберёт лиды в `/api/waitlist`), а `deploy/nginx_viral_safeguards.conf` применён в `nginx-proxy` (видео `/media/skv-demo.mp4` и `503.html` идут из nginx, не из Python).
2. **Прикрыть лендинг Cloudflare-кэшем:** включить Cache Rule (`Cache Everything`) на `/`, `/guide`, `/connect`, `/features`, `/media/*`, `/favicon.*` (при этом **Bypass** для `/api/*`, `/mcp*`, `/profile`). При хаброэффекте/DDoS включать *Under Attack Mode* только на HTML-лендинги — не ломать живых MCP-агентов.
3. **Сбросить тяжёлый CPU/I/O балласт (graceful degradation):** ограничить `/mcp/k/demo/` жёстким `limit_req` в nginx (или временно убрать `/data/skv/.demo_key` — `mcp/auth_asgi.py:163` корректно отдаст 503 с ссылкой на `/profile`); при перегрузке CPU временно выставить `SKV_NO_BATCH=1` и `SKV_PASSAGE_RR=0` (FTS5-поиск и запись памяти продолжат работать мгновенно, векторы догонятся ночью).
4. **Расширить потолок соединений и быстро добавить ядра:** поднять `worker_connections 4096` в `nginx-proxy` и проверить `LimitNOFILE=65536` у `skv-mcp-public.service`; при устойчивой загрузке CPU >90% сделать вертикальный resize VPS (+2× vCPU/RAM — 5 минут планового простоя под дружелюбным `503.html`).
5. **Защитить существующих пользователей (правило №1):** разделить `limit_req` в nginx на два класса — жёсткий для анонимного трафика, регистраций и демо; широкий для трафика с `Authorization: Bearer sk_...` и `/mcp/k/sk_.../`. Если диск >85% — временно сократить локальное хранение в `ops/nightly_backup.sh` с 3 копий до 1, полагаясь на offsite-копию.
